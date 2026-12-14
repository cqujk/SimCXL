CXX ?= g++
CXXFLAGS ?= -O2 -g -std=c++17 -Wall -Wextra -Wpedantic
LDFLAGS ?= -static

.PHONY: all acceptance clean
all: acceptance
acceptance: THLink_acceptance

THLink_acceptance: THLink_acceptance.cpp ../../src/dev/x86/THLink_acceptance_abi.h
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) $< -o $@ $(LDFLAGS)

clean:
	rm -f THLink_acceptance
