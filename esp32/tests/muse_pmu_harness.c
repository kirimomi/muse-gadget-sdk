/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/* The AXP2101 driver (muse_pmu.c) against a fake register file on a fake I2C
 * bus, for test_muse_pmu.py: one case per run, by its number. */
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "muse_pmu.c"

#define COMMON_CFG 0x10
#define PWROFF_EN 0x22
#define IRQ_LEVEL 0x27
#define INTSTS2 0x49
#define LDO_ONOFF0 0x90
#define LDO_ONOFF1 0x91
#define ALDO1_VOL 0x92
#define ALDO2_VOL 0x93
#define DLDO1_VOL 0x99

struct fake_i2c_bus { int unused; };
struct fake_i2c_dev { uint16_t addr; };

static struct fake_i2c_bus s_bus;
static struct fake_i2c_dev s_axp;
static uint8_t s_regs[256];
static int s_writes[256];      /* writes per register */
static int s_reads;
static int s_fail_read = -1, s_fail_write = -1;
static esp_err_t s_add_err;

esp_err_t i2c_master_bus_add_device(i2c_master_bus_handle_t bus, const i2c_device_config_t *cfg,
                                    i2c_master_dev_handle_t *dev)
{
    assert(bus == &s_bus && cfg->device_address == 0x34);
    if (s_add_err) {
        return s_add_err;
    }
    s_axp.addr = cfg->device_address;
    *dev = &s_axp;
    return ESP_OK;
}

esp_err_t i2c_master_transmit(i2c_master_dev_handle_t dev, const uint8_t *buf, size_t len, int timeout_ms)
{
    assert(dev == &s_axp && len == 2 && timeout_ms > 0);
    if (buf[0] == s_fail_write) {
        return ESP_ERR_TIMEOUT;
    }
    s_regs[buf[0]] = buf[1];
    s_writes[buf[0]]++;
    return ESP_OK;
}

esp_err_t i2c_master_transmit_receive(i2c_master_dev_handle_t dev, const uint8_t *wbuf, size_t wlen, uint8_t *rbuf,
                                      size_t rlen, int timeout_ms)
{
    assert(dev == &s_axp && wlen == 1 && rlen == 1 && timeout_ms > 0);
    s_reads++;
    if (wbuf[0] == s_fail_read) {
        return ESP_ERR_TIMEOUT;
    }
    *rbuf = s_regs[wbuf[0]];
    return ESP_OK;
}

static int total_writes(void)
{
    int n = 0;
    for (int i = 0; i < 256; i++) {
        n += s_writes[i];
    }
    return n;
}

/* Init: 10 s hold-off in REG27[3:2], every other bit kept. It leaves REG22
 * and REG10 as they are: boards that don't talk on PWR keep the PMU's own
 * key shutdowns, and those that do turn them on themselves. */
static void init_sets_hold_off_only(void)
{
    s_regs[IRQ_LEVEL] = 0x31;    /* IRQLEVEL 2.5 s, OFFLEVEL 4 s, ONLEVEL 512 ms */
    s_regs[PWROFF_EN] = 0x05;    /* over-temperature on, restart; key shutdown off */
    s_regs[COMMON_CFG] = 0x34;   /* 16 s shutdown on */
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
    assert(s_regs[IRQ_LEVEL] == 0x3D);
    assert(s_regs[PWROFF_EN] == 0x05 && s_writes[PWROFF_EN] == 0);
    assert(s_regs[COMMON_CFG] == 0x34 && s_writes[COMMON_CFG] == 0);
    assert(muse_pmu_init(&s_bus, false) == ESP_OK);
    assert(s_writes[PWROFF_EN] == 0 && s_writes[COMMON_CFG] == 0);
}

/* The setter changes REG22[1] and nothing else. */
static void setter_changes_only_bit1(void)
{
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
    for (int start = 0; start < 8; start++) {
        memset(s_writes, 0, sizeof(s_writes));
        s_regs[PWROFF_EN] = (uint8_t)start;
        assert(muse_pmu_set_key_shutdown(false) == ESP_OK);
        assert(s_regs[PWROFF_EN] == (start & ~0x02));
        assert(muse_pmu_set_key_shutdown(true) == ESP_OK);
        assert(s_regs[PWROFF_EN] == (start | 0x02));
        assert(s_writes[PWROFF_EN] == 2 && total_writes() == 2);
    }
}

/* A failed read writes nothing; a failed read or write is returned. */
static void errors_are_returned(void)
{
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
    s_regs[PWROFF_EN] = 0x07;
    memset(s_writes, 0, sizeof(s_writes));
    s_fail_read = PWROFF_EN;
    assert(muse_pmu_set_key_shutdown(false) == ESP_ERR_TIMEOUT);
    assert(total_writes() == 0 && s_regs[PWROFF_EN] == 0x07);
    s_fail_read = -1;
    s_fail_write = PWROFF_EN;
    assert(muse_pmu_set_key_shutdown(false) == ESP_ERR_TIMEOUT);
    assert(s_regs[PWROFF_EN] == 0x07);
    /* Init doesn't touch REG22, so a PMU that won't take it still comes up
     * (keys, battery, rails); the board's own turn-on reports the failure. */
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
    s_fail_write = -1;
    s_fail_read = PWROFF_EN;
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
}

/* REG10[2], the 16 s shutdown: cleared on PWR's press only if it was on, put
 * back at the release, every other bit kept and the self-clearing command
 * bits (restart, power off) never written as 1. */
static void sixteen_second_shutdown_follows_the_hold(void)
{
    assert(muse_pmu_init(&s_bus, false) == ESP_OK);
    s_regs[PWROFF_EN] = 0x06;
    s_regs[COMMON_CFG] = 0x37;   /* 16 s on; bits 1:0 as if they read back set */
    assert(muse_pmu_set_key_shutdown(false) == ESP_OK);
    assert(s_regs[PWROFF_EN] == 0x04 && s_regs[COMMON_CFG] == 0x30);
    /* A second press (a missed release) keeps what to put back. */
    assert(muse_pmu_set_key_shutdown(false) == ESP_OK);
    assert(s_writes[COMMON_CFG] == 1);
    s_regs[COMMON_CFG] = 0x10;   /* something else changed bit 5 meanwhile: kept */
    assert(muse_pmu_set_key_shutdown(true) == ESP_OK);
    assert(s_regs[PWROFF_EN] == 0x06 && s_regs[COMMON_CFG] == 0x14 && s_writes[COMMON_CFG] == 2);
    /* Released again: REG10 was put back, so it's left alone. */
    assert(muse_pmu_set_key_shutdown(true) == ESP_OK && s_writes[COMMON_CFG] == 2);

    /* Off, as the datasheet has it: never written at all. */
    s_regs[COMMON_CFG] = 0x30;
    assert(muse_pmu_set_key_shutdown(false) == ESP_OK);
    assert(muse_pmu_set_key_shutdown(true) == ESP_OK);
    assert(s_regs[COMMON_CFG] == 0x30 && s_writes[COMMON_CFG] == 2);
}

/* Each shutdown is tried even if the other can't be, and a 16 s shutdown that
 * couldn't be put back is tried again at the next release. */
static void sixteen_second_errors(void)
{
    assert(muse_pmu_init(&s_bus, false) == ESP_OK);
    s_regs[PWROFF_EN] = 0x06;
    s_regs[COMMON_CFG] = 0x34;
    s_fail_write = PWROFF_EN;
    assert(muse_pmu_set_key_shutdown(false) == ESP_ERR_TIMEOUT);
    assert(s_regs[PWROFF_EN] == 0x06 && s_regs[COMMON_CFG] == 0x30);
    s_fail_write = COMMON_CFG;
    assert(muse_pmu_set_key_shutdown(true) == ESP_ERR_TIMEOUT);
    assert(s_regs[PWROFF_EN] == 0x06 && s_regs[COMMON_CFG] == 0x30);
    s_fail_write = -1;
    assert(muse_pmu_set_key_shutdown(true) == ESP_OK);
    assert(s_regs[COMMON_CFG] == 0x34);
    /* An unreadable REG10 is left alone; REG22 still goes off. */
    s_fail_read = COMMON_CFG;
    int before = s_writes[COMMON_CFG];
    assert(muse_pmu_set_key_shutdown(false) == ESP_ERR_TIMEOUT);
    assert(s_regs[PWROFF_EN] == 0x04 && s_writes[COMMON_CFG] == before);
    s_fail_read = -1;
    assert(muse_pmu_set_key_shutdown(true) == ESP_OK && s_regs[COMMON_CFG] == 0x34);
}

/* Without a PMU, nothing goes on the bus. */
static void no_pmu(void)
{
    assert(muse_pmu_set_key_shutdown(false) == ESP_ERR_INVALID_STATE);
    assert(muse_pmu_set_key_shutdown(true) == ESP_ERR_INVALID_STATE);
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO1 | MUSE_PMU_LDO_ALDO2, false) == ESP_ERR_INVALID_STATE);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, 1800) == ESP_ERR_INVALID_STATE);
    assert(s_reads == 0 && total_writes() == 0);
    s_add_err = ESP_FAIL;
    assert(muse_pmu_init(&s_bus, true) == ESP_FAIL);
    assert(muse_pmu_set_key_shutdown(true) == ESP_ERR_INVALID_STATE);
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO1, true) == ESP_ERR_INVALID_STATE);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO2, 3300) == ESP_ERR_INVALID_STATE);
    assert(s_reads == 0 && total_writes() == 0);
}

/* LDO enable bits (0x90 / 0x91): sets and clears only the requested rails,
 * preserving every other rail (camera/backlight/etc.) and skipping redundant writes. */
static void ldo_onoff_changes_only_selected_bits(void)
{
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
    memset(s_writes, 0, sizeof(s_writes));
    s_regs[LDO_ONOFF0] = 0xBF;   /* ALDO1-4, BLDO1-2, DLDO1 on */
    s_regs[LDO_ONOFF1] = 0x01;   /* DLDO2 on */

    /* Cut ALDO1 (bit0) and ALDO2 (bit1): other bits stay intact. */
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO1 | MUSE_PMU_LDO_ALDO2, false) == ESP_OK);
    assert(s_regs[LDO_ONOFF0] == 0xBC && s_regs[LDO_ONOFF1] == 0x01);
    assert(s_writes[LDO_ONOFF0] == 1 && s_writes[LDO_ONOFF1] == 0);

    /* Idempotent: already off -> no write. */
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO1 | MUSE_PMU_LDO_ALDO2, false) == ESP_OK);
    assert(s_writes[LDO_ONOFF0] == 1);

    /* Restore ALDO1 alone (not swapped with ALDO2!). */
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO1, true) == ESP_OK);
    assert(s_regs[LDO_ONOFF0] == 0xBD && s_writes[LDO_ONOFF0] == 2);

    /* Restore ALDO2 alone. */
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO2, true) == ESP_OK);
    assert(s_regs[LDO_ONOFF0] == 0xBF && s_writes[LDO_ONOFF0] == 3);

    /* DLDO2 in REG 0x91 bit0. */
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_DLDO2, false) == ESP_OK);
    assert(s_regs[LDO_ONOFF1] == 0x00 && s_writes[LDO_ONOFF1] == 1);
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_DLDO2, true) == ESP_OK);
    assert(s_regs[LDO_ONOFF1] == 0x01 && s_writes[LDO_ONOFF1] == 2);

    /* Out-of-range mask rejected with no I2C writes. */
    int before = total_writes();
    assert(muse_pmu_set_ldo(0x200u, true) == ESP_ERR_INVALID_ARG);
    assert(total_writes() == before);

    /* I2C read/write errors propagate cleanly. */
    s_fail_read = LDO_ONOFF0;
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO1, false) == ESP_ERR_TIMEOUT);
    s_fail_read = -1;
    s_fail_write = LDO_ONOFF0;
    assert(muse_pmu_set_ldo(MUSE_PMU_LDO_ALDO1, false) == ESP_ERR_TIMEOUT);
    assert(s_regs[LDO_ONOFF0] == 0xBF);
    s_fail_write = -1;
}

/* LDO voltage registers: ALDO1=0x92 (1800 mV -> 13), ALDO2=0x93 (3300 mV -> 28),
 * DLDO1=0x99 (max 3400 mV -> 29); invalid rails/voltages rejected without I2C writes. */
static void ldo_voltage_registers(void)
{
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
    memset(s_writes, 0, sizeof(s_writes));
    s_regs[LDO_ONOFF0] = 0x00;

    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, 1800) == ESP_OK);
    assert(s_regs[ALDO1_VOL] == 13 && s_writes[ALDO1_VOL] == 1);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO2, 3300) == ESP_OK);
    assert(s_regs[ALDO2_VOL] == 28 && s_writes[ALDO2_VOL] == 1);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_DLDO1, 3400) == ESP_OK);
    assert(s_regs[DLDO1_VOL] == 29 && s_writes[DLDO1_VOL] == 1);
    assert(s_regs[LDO_ONOFF0] == 0x00 && s_writes[LDO_ONOFF0] == 0);   /* enable untouched */

    int before = total_writes();
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1 | MUSE_PMU_LDO_ALDO2, 1800) == ESP_ERR_INVALID_ARG);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_CPUSLDO, 1000) == ESP_ERR_INVALID_ARG);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_DLDO2, 1000) == ESP_ERR_INVALID_ARG);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, 400) == ESP_ERR_INVALID_ARG);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, 1850) == ESP_ERR_INVALID_ARG);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, 3600) == ESP_ERR_INVALID_ARG);
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_DLDO1, 3500) == ESP_ERR_INVALID_ARG);
    assert(total_writes() == before);

    s_fail_write = ALDO1_VOL;
    assert(muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, 500) == ESP_ERR_TIMEOUT);
    assert(s_regs[ALDO1_VOL] == 13);
    s_fail_write = -1;
}

/* A failed muse_pmu_set_key_shutdown(true) retries on the next healthy idle
 * muse_pmu_poll_key(), skips retrying while I2C is failing, and is cancelled
 * by a new press (set_key_shutdown(false)). */
static void key_shutdown_restore_retries_on_poll(void)
{
    assert(muse_pmu_init(&s_bus, true) == ESP_OK);
    s_regs[PWROFF_EN] = 0x06;
    s_regs[COMMON_CFG] = 0x34;
    s_regs[INTSTS2] = 0x00;

    /* Hold disables both 10 s and 16 s shutdowns. */
    assert(muse_pmu_set_key_shutdown(false) == ESP_OK);
    assert(s_regs[PWROFF_EN] == 0x04 && s_regs[COMMON_CFG] == 0x30);

    /* Release fails on REG_PWROFF_EN: retry stays armed. */
    s_fail_write = PWROFF_EN;
    assert(muse_pmu_set_key_shutdown(true) == ESP_ERR_TIMEOUT);
    assert(s_regs[PWROFF_EN] == 0x04 && s_regs[COMMON_CFG] == 0x34);

    /* While I2C is still failing on poll, no spurious writes happen. */
    memset(s_writes, 0, sizeof(s_writes));
    s_fail_read = INTSTS2;
    assert(muse_pmu_poll_key() == 0 && total_writes() == 0);
    s_fail_read = -1;
    s_fail_write = -1;

    /* First healthy idle poll restores REG_PWROFF_EN bit 1 once. */
    assert(muse_pmu_poll_key() == 0);
    assert(s_regs[PWROFF_EN] == 0x06 && s_writes[PWROFF_EN] == 1);
    /* Subsequent idle polls do not write again. */
    assert(muse_pmu_poll_key() == 0 && s_writes[PWROFF_EN] == 1);

    /* A failed release followed by a new press cancels the pending restore. */
    assert(muse_pmu_set_key_shutdown(false) == ESP_OK);
    s_fail_write = PWROFF_EN;
    assert(muse_pmu_set_key_shutdown(true) == ESP_ERR_TIMEOUT);
    s_fail_write = -1;
    assert(muse_pmu_set_key_shutdown(false) == ESP_OK);
    memset(s_writes, 0, sizeof(s_writes));
    assert(muse_pmu_poll_key() == 0 && s_regs[PWROFF_EN] == 0x04 && total_writes() == 0);
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    switch (atoi(argv[1])) {
    case 0: init_sets_hold_off_only(); break;
    case 1: setter_changes_only_bit1(); break;
    case 2: errors_are_returned(); break;
    case 3: no_pmu(); break;
    case 4: sixteen_second_shutdown_follows_the_hold(); break;
    case 5: sixteen_second_errors(); break;
    case 6: ldo_onoff_changes_only_selected_bits(); break;
    case 7: ldo_voltage_registers(); break;
    case 8: key_shutdown_restore_retries_on_poll(); break;
    default: return 2;
    }
    return 0;
}
