@0x83a5224ecfa22ded;

using Anot = import "rpp_common/anot.capnp";

interface Unrelated $Anot.plugin("Unrelated") {
  echo @0 (value :Float64) -> (result :Float64);
}
