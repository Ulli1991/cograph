#include "data.h"
Particle *P = nullptr;
double kernel(double x) { return x * x * VALUE; }
void kick(int n) {
  parallel_for(n, [=](int i) { P[i].vel += kernel(P[i].mass); });
}
void drift(int n) {
#ifdef FEATURE_A
  for (int i = 0; i < n; i++) P[i].energy = 0;
#else
  for (int i = 0; i < n; i++) P[i].mass *= 2.0;
#endif
}
namespace legacy { void run() {} }
#include "ext/launch.h"
struct ZeroVel { void operator()(int i) const { P[i].vel = 0.0; } };
void reset(int n) { launch(n, ZeroVel{}); }
