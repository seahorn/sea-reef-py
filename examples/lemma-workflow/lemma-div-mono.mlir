module {
  sea.program @lemma.div_mono {
    %x = sea.nondet "x" [0] : i32
    %y = sea.nondet "y" [1] : i32
    %le = sea.icmp ule, %x, %y : i32
    sea.assume %le
    %c4 = sea.const 4 : i32
    %dx = sea.udiv %x, %c4 : i32
    %dy = sea.udiv %y, %c4 : i32
    %ok = sea.icmp ule, %dx, %dy : i32
    sea.assert %ok
    sea.halt
  }
}
