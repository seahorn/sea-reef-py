module {
  sea.lemma @div_mono requires {
    ^bb0(%x: i32, %y: i32):
      %le = sea.icmp ule, %x, %y : i32
      sea.yield %le : i1
  } body {
    ^bb0(%x: i32, %y: i32):
      sea.lemma.end
  } ensures {
    ^bb0(%x: i32, %y: i32):
      %c4 = sea.const 4 : i32
      %dx = sea.udiv %x, %c4 : i32
      %dy = sea.udiv %y, %c4 : i32
      %ok = sea.icmp ule, %dx, %dy : i32
      sea.yield %ok : i1
  }

  sea.program @main {
    %x = sea.nondet "x" [0] : i32
    %y = sea.nondet "y" [1] : i32
    %le = sea.icmp ule, %x, %y : i32
    sea.assume %le
    sea.apply @div_mono(%x, %y : i32, i32)
    %c4 = sea.const 4 : i32
    %dx = sea.udiv %x, %c4 : i32
    %dy = sea.udiv %y, %c4 : i32
    %ok = sea.icmp ule, %dx, %dy : i32
    sea.assert %ok
    sea.halt
  }
}
