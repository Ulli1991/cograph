#pragma once
// stands in for a parallel library header outside the indexed tree
template <class F> void launch(int n, const F &f) { for (int i = 0; i < n; i++) f(i); }
