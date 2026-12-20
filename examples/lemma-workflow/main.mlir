module {
  sea.program @main {
    %x = sea.nondet "x" [0] : i32
    %y = sea.nondet "y" [1] : i32
    %le = sea.icmp ule, %x, %y : i32
    sea.assume %le
    sea.assert %le
    %c4 = sea.const 4 : i32
    %dx = sea.udiv %x, %c4 : i32
    %dy = sea.udiv %y, %c4 : i32
    %ens = sea.icmp ule, %dx, %dy : i32
    sea.assume %ens
    sea.assert %ens
    sea.halt
  }
}
