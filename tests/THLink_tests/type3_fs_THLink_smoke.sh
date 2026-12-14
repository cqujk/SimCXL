#!/bin/bash
export PATH=/sbin:/usr/sbin:/bin:/usr/bin:/usr/local/bin
printf '\nFS_THLink_BOOT_READY\n'
m5 exit

printf 'FS_THLink_TIMING_BEGIN\n'
uname -a
numactl -H
if [ "$?" -ne 0 ]; then
    printf 'FS_THLink_TEST_FAIL: numactl could not enumerate NUMA nodes\n'
else
    numactl -N 0 -m 1 /home/test_code/simple_test
    result=$?
    if [ "$result" -eq 0 ]; then
        printf 'FS_THLink_TEST_PASS: simple_test completed on NUMA node 1\n'
    else
        printf 'FS_THLink_TEST_FAIL: simple_test exit status %s\n' "$result"
    fi
fi
m5 exit
