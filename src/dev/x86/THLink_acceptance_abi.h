/* Shared simulator/guest register ABI. All accesses are little endian u32. */
#ifndef THLINK_ACCEPTANCE_ABI_H
#define THLINK_ACCEPTANCE_ABI_H

#define THLINK_CONTROL_BAR 2u
#define THLINK_CONTROL_BASE 0x1000u
#define THLINK_CONTROL_SIZE 0x1000u
#define THLINK_MAGIC_VALUE 0x54484c4bu
#define THLINK_ABI_VERSION 1u
#define THLINK_DMA_MAX_BYTES 65536u
#define THLINK_MAX_COUNT 1000000u

#define THLINK_MAGIC 0x00u
#define THLINK_VERSION 0x04u
#define THLINK_OP 0x08u
#define THLINK_STATUS 0x0cu
#define THLINK_WIDTH 0x10u
#define THLINK_COUNT 0x14u
#define THLINK_ADDR_LO 0x18u
#define THLINK_ADDR_HI 0x1cu
#define THLINK_SRC_LO THLINK_ADDR_LO
#define THLINK_SRC_HI THLINK_ADDR_HI
#define THLINK_DST_LO 0x20u
#define THLINK_DST_HI 0x24u
#define THLINK_OPERAND_LO 0x28u
#define THLINK_OPERAND_HI 0x2cu
#define THLINK_COMPARE_LO 0x30u
#define THLINK_COMPARE_HI 0x34u
#define THLINK_LENGTH 0x38u
#define THLINK_COMPLETED 0x3cu
#define THLINK_RESULT_LO 0x40u
#define THLINK_RESULT_HI 0x44u
#define THLINK_ERROR 0x48u
#define THLINK_START 0x4cu
#define THLINK_DEV_BASE_LO 0x50u
#define THLINK_DEV_BASE_HI 0x54u
#define THLINK_DEV_SIZE_LO 0x58u
#define THLINK_DEV_SIZE_HI 0x5cu

#define THLINK_OP_ADD 1u
#define THLINK_OP_AND 2u
#define THLINK_OP_OR 3u
#define THLINK_OP_XOR 4u
#define THLINK_OP_CSWAP 5u
#define THLINK_OP_DMA_COPY 6u

#define THLINK_STATUS_IDLE 0u
#define THLINK_STATUS_BUSY 1u
#define THLINK_STATUS_DONE 2u
#define THLINK_STATUS_ERROR 3u

#define THLINK_ERROR_NONE 0u
#define THLINK_ERROR_REGISTER 1u
#define THLINK_ERROR_BUSY 2u
#define THLINK_ERROR_OPCODE 3u
#define THLINK_ERROR_WIDTH 4u
#define THLINK_ERROR_COUNT 5u
#define THLINK_ERROR_ADDRESS 6u
#define THLINK_ERROR_LENGTH 7u
#define THLINK_ERROR_LEGACY_BUSY 8u
#define THLINK_ERROR_MEMORY 9u
#define THLINK_ERROR_MODE 10u

/*
 * START=1 snapshots all writable parameters. Writes while BUSY are rejected,
 * leave the active command intact, and report ERROR_BUSY in ERROR. COMPLETED
 * counts completed atomics, or bytes copied after the DMA write has completed.
 * RESULT is the old value returned by the last completed atomic. For CSWAP,
 * COMPARE is the expected value and OPERAND is the replacement value.
 */

#endif
