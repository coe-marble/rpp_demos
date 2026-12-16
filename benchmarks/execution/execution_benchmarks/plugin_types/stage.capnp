@0xf193ff2279b81d8e;

using Anot = import "rpp_common/anot.capnp";

interface Stage $Anot.plugin("Stage") {
  step @0 (value :UInt64) -> (result :UInt64);
}
