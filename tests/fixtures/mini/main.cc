#include "data.h"
namespace legacy { void run(); }
struct Impl : Base { void step() override { kick(1); } };
void run() { drift(1); Base *b = new Impl; b->step(); legacy::run(); delete b; }
int main() { run(); return 0; }
