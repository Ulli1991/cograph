#pragma once
#include "../demo_config.h"
struct Particle { double mass; double vel; double energy; };
extern Particle *P;
template <class F> void parallel_for(int n, F f) { for (int i = 0; i < n; i++) f(i); }
double kernel(double x);
void kick(int n);
void drift(int n);
struct Base { virtual void step() = 0; virtual ~Base() {} };
