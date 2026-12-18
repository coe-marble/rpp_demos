"""RPP script / ROS node-pair benchmark worker. Started by run.py."""

import argparse
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import csv
import json
import os
import subprocess
import sys
from pathlib import Path
import threading
import time

from measurement import WARMUP_SEQUENCE, async_window, measure, wait_file, write_json


def validate(message, sequence, expected_payload, use_view=False):
    # Keep the response alive until the borrowed field has been checked.
    # A missing view API must fail the diagnostic, never fall back to a copy.
    payload = message.get_data_as_view("payload") if use_view else message.payload
    validate_payload(message.sequence, payload, sequence, expected_payload)


def validate_payload(actual_sequence, payload, sequence, expected_payload):
    valid = actual_sequence == sequence and len(payload) == len(expected_payload)
    if sequence == 0:
        valid = valid and payload == expected_payload
    elif payload:
        valid = valid and payload[0] == 0x5a and payload[-1] == 0x5a
    if not valid:
        raise RuntimeError("Response sequence/payload mismatch")


def native_client(stack, process, config):
    # Load the extension from the same installation as the component server.
    directory = str(Path(config["cpp_server"]).resolve().parent)
    sys.path.insert(0, directory)
    try:
        from _rpp_bench_native import Client
    finally:
        sys.path.pop(0)
    child = subprocess.Popen(process.command_args)

    def reap():
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    stack.callback(reap)
    client = Client(process.port, config["watchdog_slack_s"] + config["reply_timeout_s"])
    stack.callback(client.shutdown)
    return client


def rpp(config):
    state = json.loads(Path(config["state"]).read_text(encoding="utf-8"))
    os.environ["RPP_HOME"] = state["home"]
    from rpp_plugin_registrator.library_manager import LibraryManager
    from rpp_py.build_requests import ScriptDescriptionPath, ScriptRequest
    from rpp_py.context_builder import ComponentRuntimeBuilder
    from rpp_py.data_manager import DataManager
    from rpp_py.capnp_schema import get_struct_class
    from rpp_py.logger import RppLogger, LoggerOptions, LogLevel

    manager = LibraryManager(rpp_home=Path(state["home"]))
    logger = RppLogger(LoggerOptions(level=LogLevel.ERROR, name="benchmark"))
    builder = ComponentRuntimeBuilder(logger=logger, data_manager=DataManager(
        library_manager=manager, workspace_path=state["workspace"]))
    placement = config["placement"]
    with ExitStack() as stack:
        script = builder.build_script(ScriptRequest(ScriptDescriptionPath(
            state["scripts"][f"python_{placement}"])))
        stack.callback(lambda: script.close().require_success("close benchmark script"))
        script.configure().require_success("configure script")
        context = script.get_context()
        context.activate_subcomponents().require_success("activate script endpoints")
        source = context.get_subcomponent_instance("source")
        if placement == "native":
            responder = context.get_subcomponent_instance("responder")
        else:
            from rpp_py.adapter_info import AdapterClientParams
            from rpp_py.plugin_loader import PluginAdapter
            from rpp_py.external_component_process import (
                ExternalComponentProcess, CppExternalComponentProcess, ExternalComponentSpec)

            record = state["responders"][config["receiver"]]
            info = manager.get_plugin_info_from_lib(record["plugin"])
            responder = PluginAdapter.create_client(manager, info, AdapterClientParams(
                plugin_name=record["plugin"], connection_name="benchmark"), logger=logger)
            arguments = dict(components=[(responder, ExternalComponentSpec(
                record["path"], record["plugin"], "benchmark",
                "communication_benchmarks::Endpoint"))], rpp_home=state["home"], logger=logger)
            if config["receiver"] == "cpp":
                process = CppExternalComponentProcess(command=config["cpp_server"], **arguments)
            else:
                process = ExternalComponentProcess(
                    command=config["python_server"], **arguments)
            if config.get("python_mode") in ("native-copy", "native-borrow"):
                client = native_client(stack, process, config)
            else:
                stack.callback(process.close)
                process.prepare()
                process.configure_component("benchmark").require_success("configure responder")
                process.activate_component("benchmark").require_success("activate responder")
                # Shutdown closes the host and its managed lifecycle outside timing.

        from rpp_plugin_types.communication_benchmarks import Endpoint
        size = config["payload_bytes"]
        fresh = config["buffer_policy"] == "fresh"
        use_view = config.get("reply_access") == "view"
        expected_payload = b"\x5a" * size
        prepared = Endpoint.Packet(sequence=0, payload=expected_payload)
        schema = get_struct_class("communication_benchmarks", "Packet")
        serialized_bytes = len(schema.new_message(**prepared.as_dict()).to_bytes())

        def request(sequence):
            packet = Endpoint.Packet(sequence=0, payload=b"\x5a" * size) if fresh else prepared
            packet.sequence = sequence
            # The script includes both source and responder dispatches.
            return source.exchange(packet)

        if config.get("python_mode") in ("native-copy", "native-borrow"):
            borrow = config["python_mode"] == "native-borrow"

            def native_exchange(sequence):
                packet = request(sequence)
                reply = (client.exchange(packet.sequence, packet.payload) if borrow else
                         client.exchange(packet.sequence, packet.payload, borrow=False))
                validate_payload(reply.sequence, memoryview(reply), sequence, expected_payload)
                if reply.borrowed != borrow:
                    raise RuntimeError("Payload ineligible for native borrowing. Refusing mislabeled sample.")
                return True

            measure(config, native_exchange, serialized_bytes, full_validation=lambda: native_exchange(0),
                    metadata={"python_mode": config["python_mode"], "reply_access": "view",
                              "transport": "capnp_rpc_tcp_loopback", "request_borrowed": borrow})
            return

        def exchange(sequence):
            validate(responder.exchange(request(sequence)), sequence, expected_payload, use_view)
            return True

        if config.get("python_mode") == "async":
            # Submit a whole window once. File barriers and process lifecycle stay
            # on the worker thread, and the RPC loop remains free between releases.
            executor = responder._component_call_executor

            async def exchange_async(sequence):
                reply = await responder.exchange_async(request(sequence))
                validate(reply, sequence, expected_payload, use_view)
                return True

            def run_window(*args, **kwargs):
                return executor.call(async_window(*args, **kwargs))

            measure(config, exchange_async, serialized_bytes,
                    full_validation=lambda: executor.call(exchange_async(0)), run_window=run_window,
                    metadata={"reply_access": config["reply_access"], "python_mode": "async",
                              "transport": "capnp_rpc_tcp_loopback"})
            return

        transport = "direct_plugin_calls" if placement == "native" else "capnp_rpc_tcp_loopback"
        measure(config, exchange, serialized_bytes, full_validation=lambda: exchange(0),
                metadata={"reply_access": config.get("reply_access"), "transport": transport})


def measure_ros(config, packet_type, send):
    from rclpy.serialization import serialize_message
    from rclpy.utilities import get_rmw_implementation_identifier

    size = config["payload_bytes"]
    fresh = config["buffer_policy"] == "fresh"

    def prepare():
        return packet_type(sequence=0, payload=array("B", [0x5a]) * size)

    prepared = prepare()
    expected_payload = prepared.payload
    streaming = config["protocol"] == "stream"

    def exchange(sequence):
        packet = prepare() if fresh else prepared
        packet.sequence = sequence
        response = send(packet)
        if streaming:
            return response
        validate(response, sequence, expected_payload)
        return True

    transport = "rclpy_same_process_rmw" if config["placement"] == "native" else "rmw_inter_process"
    measure(config, exchange, len(serialize_message(prepared)), full_validation=lambda: exchange(0),
            metadata={"transport": "rmw_service" if config["protocol"] == "service" else transport,
                      "rmw": get_rmw_implementation_identifier()})


def ros_service(config, executor, sender, receiver):
    from rpp_communication_benchmarks.srv import Echo

    name = config["topic"] + "/echo"

    def respond(request, response):
        response.sequence = request.sequence
        response.payload = request.payload
        return response

    if receiver:
        receiver.create_service(Echo, name, respond)
    if not sender:
        executor.spin()
        return
    client = sender.create_client(Echo, name)
    if not client.wait_for_service(timeout_sec=config["startup_timeout_s"]):
        raise TimeoutError("Service discovery timed out")

    def call(request):
        future = client.call_async(request)
        executor.spin_until_future_complete(future)
        return future.result()

    measure_ros(config, Echo.Request, call)


def wait_for_match(config, publisher, subscription=None):
    deadline = time.monotonic() + config["startup_timeout_s"]
    while (not publisher.get_subscription_count() or
           (subscription is not None and not subscription.get_publisher_count())):
        if time.monotonic() >= deadline:
            raise TimeoutError("ROS endpoint discovery timed out")
        time.sleep(0.01)


def ros_topics(config, executor, sender, receiver, qos):
    from rpp_communication_benchmarks.msg import Packet

    request_topic = config["topic"] + "/request"
    reply_topic = config["topic"] + "/reply"
    echo_ready = Path(config["directory"]) / "echo_ready.json"
    if receiver:
        echo = receiver.create_publisher(Packet, reply_topic, qos)
        requests = receiver.create_subscription(Packet, request_topic, echo.publish, qos)
        if not sender:
            # Match both legs before the first volatile echo, including when
            # the other process uses the C++ worker.
            wait_for_match(config, echo, requests)
            write_json(echo_ready, {"matched": True})
            executor.spin()
            return
    received = None

    def receive(message):
        nonlocal received
        received = message

    publisher = sender.create_publisher(Packet, request_topic, qos)
    replies = sender.create_subscription(Packet, reply_topic, receive, qos)
    wait_for_match(config, publisher, replies)
    if not receiver:
        wait_file(echo_ready, timeout=config["startup_timeout_s"])

    def send(packet):
        nonlocal received
        received = None
        publisher.publish(packet)
        # One outstanding exchange. Late replies count against the same
        # non-preemptive deadline as synchronous RPP calls.
        while received is None:
            executor.spin_once()
        return received

    measure_ros(config, Packet, send)


def ros_stream(config, executor, sender, receiver, qos):
    from rpp_communication_benchmarks.msg import Packet

    topic = config["topic"] + "/frames"
    directory = Path(config["directory"])
    probe = directory / "probe.json"
    arrivals = []
    stop = threading.Event()

    def receive(frame):
        timestamp = time.monotonic_ns()
        validate(frame, frame.sequence, expected_payload)
        if frame.sequence == 0:
            write_json(probe, {"valid": True})
        elif frame.sequence < WARMUP_SEQUENCE:
            arrivals.append((frame.sequence, timestamp))

    def listen():
        while not stop.is_set():
            executor.spin_once(timeout_sec=0.01)

    def send(packet):
        publisher.publish(packet)
        if packet.sequence != 0:
            return True
        # Only the full-payload probe waits for the receiver.
        try:
            wait_file(probe, timeout=0.1)
            return True
        except TimeoutError:
            return False

    if receiver:
        expected_payload = array("B", [0x5a]) * config["payload_bytes"]
        receiver.create_subscription(Packet, topic, receive, qos)
    if sender:
        publisher = sender.create_publisher(Packet, topic, qos)
    with ThreadPoolExecutor(max_workers=1) as pool:
        listener = pool.submit(listen) if receiver else None
        try:
            if sender:
                wait_for_match(config, publisher)
                measure_ros(config, Packet, send)
            else:
                wait_file(directory / "release", timeout=config["receiver_timeout_s"])
        finally:
            stop.set()
        if listener:
            listener.result()
            with (directory / "received.csv").open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(("sequence", "received_ns"))
                writer.writerows(arrivals)


def ros(config, echo_only):
    import rclpy
    from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy

    rclpy.init(args=[])
    executor = SingleThreadedExecutor()
    nodes = []

    def node(name):
        endpoint = Node(name)
        nodes.append(endpoint)
        executor.add_node(endpoint)
        return endpoint

    try:
        sender = None if echo_only else node("benchmark_source")
        receiver = (node("benchmark_receiver")
                    if echo_only or config["placement"] == "native" else None)
        if echo_only:
            from rclpy.utilities import get_rmw_implementation_identifier
            write_json(Path(config["directory"]) / "receiver.json", {
                "version": 2, "protocol": config["protocol"], "rmw": get_rmw_implementation_identifier()})
        if config["protocol"] == "service":
            ros_service(config, executor, sender, receiver)
        else:
            qos = QoSProfile(depth=config["qos_depth"],
                             reliability=ReliabilityPolicy.RELIABLE
                             if config["reliability"] == "reliable" else ReliabilityPolicy.BEST_EFFORT,
                             durability=DurabilityPolicy.VOLATILE)
            run = ros_stream if config["protocol"] == "stream" else ros_topics
            run(config, executor, sender, receiver, qos)
    except ExternalShutdownException:
        # The runner stops a persistent echo only after releasing the sender.
        if not echo_only or config["protocol"] == "stream" or not (Path(config["directory"]) / "release").exists():
            raise
    finally:
        executor.shutdown()
        for endpoint in reversed(nodes):
            endpoint.destroy_node()
        rclpy.try_shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--echo", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if config["backend"] == "rpp":
        if args.echo:
            parser.error("RPP responders use the standard component server")
        rpp(config)
    else:
        ros(config, args.echo)


if __name__ == "__main__":
    main()
