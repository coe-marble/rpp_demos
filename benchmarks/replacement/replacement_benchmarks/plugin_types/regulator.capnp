@0xeae734b197bc455d;

using Anot = import "rpp_common/anot.capnp";

struct IntegralState {
  integral @0 :Float64;
}

interface Regulator $Anot.plugin("Regulator") $Anot.lifecycleState("IntegralState") {
  step @0 (error :Float64) -> (command :Float64);
  getIntegral @1 () -> (value :Float64);
}
