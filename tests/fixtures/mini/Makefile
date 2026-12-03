# systype from the environment, else Makefile.systype; quoted here as large codes do
ifdef SYSTYPE
SYSTYPE := "$(patsubst "%",%,$(SYSTYPE))"
else
include Makefile.systype
endif
# Demo_ARM: planned, no block yet
ifeq ($(SYSTYPE),"Demo_CPU")
CXX = c++
OPT = -O2 -std=c++17 -DDEMO_CPU -Wall -Iinclude
endif
ifeq ($(SYSTYPE),"Demo_GPU")
CXX = nvcc_wrapper
OPT = -O2 -std=c++17 -Iinclude
endif
# generated while the Makefile is parsed: on a fresh tree make's directory cache misses it (cograph runs two passes)
RESULT := $(shell sh make_config.sh Config.sh > demo_config.h)
OBJS = main.o physics.o
ifeq (ON,$(shell grep -q '^FEATURE_B' Config.sh && echo ON))
OBJS += extra.o
endif
demo: $(OBJS)
	$(CXX) $(OBJS) -o demo
%.o: %.cc demo_config.h
	$(CXX) $(OPT) -c $< -o $@
