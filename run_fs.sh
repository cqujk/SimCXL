#!/bin/bash

# Note: This document is intended for testing the THLink Type 3 memory expander based on the Classic memory subsystem,that is, THLink-DMSim.
# If using the O3 CPU to run the lmbench test takes too long, you can also use the following command to start the TIMING CPU for the lmbench test.
# The test results are consistent between the two CPU types, but the TIMING CPU will be much faster.
build/X86/gem5.opt -d "output/fs_lmbench_dram" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic True --test_cmd lmbench_dram.sh --cpu_type TIMING

build/X86/gem5.opt -d "output/fs_lmbench_THLink_ASIC" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic True --test_cmd lmbench_THLink.sh --cpu_type TIMING

build/X86/gem5.opt -d "output/fs_lmbench_THLink_FPGA" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic False --test_cmd lmbench_THLink.sh --cpu_type TIMING

# build/X86/gem5.opt -d "output/fs_lmbench_dram" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic True --test_cmd lmbench_dram.sh --cpu_type O3

# build/X86/gem5.opt -d "output/fs_lmbench_THLink_ASIC" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic True --test_cmd lmbench_THLink.sh --cpu_type O3

# build/X86/gem5.opt -d "output/fs_lmbench_THLink_FPGA" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic False --test_cmd lmbench_THLink.sh --cpu_type O3

build/X86/gem5.opt -d "output/fs_merci_dram" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic True --test_cmd merci_dram.sh --num_cpus 48 --cpu_type O3

build/X86/gem5.opt -d "output/fs_merci_THLink_ASIC" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic True --test_cmd merci_THLink.sh --num_cpus 48 --cpu_type O3

build/X86/gem5.opt -d "output/fs_merci_dram+THLink_ASIC" configs/example/gem5_library/x86-THLink-type3-with-classic.py --is_asic True --test_cmd merci_dram+THLink.sh --num_cpus 48 --cpu_type O3
