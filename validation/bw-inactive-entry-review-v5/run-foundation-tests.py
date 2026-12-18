#!/usr/bin/env python3
"""Test the actual RQSC parser helpers and capacity update code on a Linux host.

The C functions are extracted from the supplied kernel tree. Capacity MMIO
is mocked to inject failures; this is not a hardware or bandwidth test.
"""

import argparse
from pathlib import Path
import re
import subprocess


def function(source, name):
    match = re.search(r'(?m)^static [^;{]*\b' + name + r'\s*\([^;{]*\)\s*\{', source)
    if not match:
        raise ValueError('missing function: ' + name)
    start = match.start()
    pos = source.index('{', start) + 1
    depth = 1
    while depth:
        depth += (source[pos] == '{') - (source[pos] == '}')
        pos += 1
    return source[start:pos]


COMMON = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
#define U64_MAX UINT64_MAX
#define ERR_PTR(e) ((void *)(intptr_t)(e))
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define PTR_ERR(p) ((intptr_t)(p))
#define CBQRI_CONTROLLER_TYPE_CAPACITY 0
#define CBQRI_CONTROLLER_TYPE_BANDWIDTH 1
'''

RQSC_TEST = r'''
static void controller(u8 *data, unsigned int resources)
{
    struct acpi_table_rqsc_fields *f = (void *)data;
    memset(data, 0, 128);
    f->type = CBQRI_CONTROLLER_TYPE_BANDWIDTH;
    f->length = 24 + resources * 20;
    f->rcid = 8;
    f->mcid = 256;
    f->nres = resources;
    for (unsigned int i = 0; i < resources; i++) {
        struct acpi_table_rqsc_fields_res *r = (void *)(data + 24 + i * 20);
        r->type = 1;
        r->length = 20;
        r->id_type = 1;
    }
}

int main(void)
{
    u8 data[512];
    const u8 *position;
    const struct acpi_table_rqsc_fields *f, *next;
    const struct acpi_table_rqsc_fields_res *res;
    struct acpi_table_rqsc_fields *edit = (void *)data;
    struct acpi_table_rqsc_fields_res *first = (void *)(data + 24);
    struct acpi_table_rqsc_fields_res *second = (void *)(data + 44);

    assert(offsetof(struct acpi_table_rqsc_fields, res) == 24);
    assert(sizeof(struct acpi_table_rqsc_fields_res) == 20);
    controller(data, 2);
    controller(data + 64, 1);
    position = data;
    f = rqsc_next_controller(&position, data + 108);
    assert(!IS_ERR(f) && position == data + 64);
    assert(f->rcid == 8 && f->mcid == 256);
    res = rqsc_get_resource(f);
    assert(res == (const void *)(data + 24));
    next = rqsc_next_controller(&position, data + 108);
    assert(next == (const void *)(data + 64) && position == data + 108);
    assert(rqsc_get_resource(next) == (const void *)(data + 88));
    puts("RQSC_PASS:variable_controller_lengths");

    controller(data, 1);
    edit->length = 48;
    first->length = 24;
    assert(rqsc_get_resource(edit) == first);
    puts("RQSC_PASS:resource_specific_data_length");

    controller(data, 2);
    controller(data + 64, 1);
    second->id1 = 1;
    position = data;
    f = rqsc_next_controller(&position, data + 108);
    assert(PTR_ERR(rqsc_get_resource(f)) == -EOPNOTSUPP);
    assert(rqsc_next_controller(&position, data + 108) == (const void *)(data + 64));
    puts("RQSC_PASS:unsupported_locator_keeps_next_record");

    controller(data, 2);
    position = data;
    assert(PTR_ERR(rqsc_next_controller(&position, data + 63)) == -EINVAL);
    assert(position == data);
    puts("RQSC_PASS:truncated_controller");

    controller(data, 1);
    edit->length = 0;
    position = data;
    assert(PTR_ERR(rqsc_next_controller(&position, data + 44)) == -EINVAL);
    puts("RQSC_PASS:zero_controller_length");

    controller(data, 1);
    edit->nres = 2;
    assert(PTR_ERR(rqsc_get_resource(edit)) == -EINVAL);
    puts("RQSC_PASS:resource_count_exceeds_record");

    controller(data, 1);
    first->length = 0;
    assert(PTR_ERR(rqsc_get_resource(edit)) == -EINVAL);
    puts("RQSC_PASS:zero_resource_length");

    controller(data, 1);
    first->length = 21;
    assert(PTR_ERR(rqsc_get_resource(edit)) == -EINVAL);
    puts("RQSC_PASS:resource_exceeds_record");

    controller(data, 1);
    edit->length = 45;
    assert(PTR_ERR(rqsc_get_resource(edit)) == -EINVAL);
    puts("RQSC_PASS:unaccounted_trailing_bytes");

    controller(data, 1);
    first->id_type = 3;
    assert(PTR_ERR(rqsc_get_resource(edit)) == -EOPNOTSUPP);
    puts("RQSC_PASS:unsupported_locator_type");

    controller(data, 0);
    assert(PTR_ERR(rqsc_get_resource(edit)) == -EINVAL);
    puts("RQSC_PASS:no_resources");

    controller(data, 1);
    edit->type = 2;
    assert(PTR_ERR(rqsc_get_resource(edit)) == -EOPNOTSUPP);
    puts("RQSC_PASS:unsupported_controller_type");
    return 0;
}
'''

CACHE_MOCK = r'''
#define pr_err(...) ((void)0)
enum resctrl_conf_type { CDP_NONE, CDP_CODE, CDP_DATA };
struct cbqri_controller_info {
    int type;
    struct { int cache_level; } cache;
};
struct cbqri_controller {
    struct cbqri_controller_info *ctrl_info;
    u64 control, operand, hardware[8][2];
};
struct cbqri_resctrl_dom { struct cbqri_controller *hw_ctrl; u64 *ctrl_val; };
struct cbqri_config { u64 cbm; };
static bool is_cdp_l2_enabled, is_cdp_l3_enabled;
enum fault_type { NO_FAULT, CONFIG_BEFORE, CONFIG_AFTER, READ_FAILURE, READ_MISMATCH };
static enum fault_type fault;
static unsigned int config_calls, read_calls, expected_at;

static u64 cbqri_readq(struct cbqri_controller *ctrl, int off)
{
    return off == CBQRI_CC_ALLOC_CTL_OFF ? ctrl->control : ctrl->operand;
}

static void cbqri_writeq(struct cbqri_controller *ctrl, int off, u64 value)
{
    unsigned int op, rcid, at, status = 1;
    if (off == CBQRI_CC_BLOCK_MASK_OFF) {
        ctrl->operand = value;
        return;
    }
    op = (value >> CBQRI_CONTROL_REGISTERS_OP_SHIFT) & CBQRI_CONTROL_REGISTERS_OP_MASK;
    rcid = (value >> CBQRI_CONTROL_REGISTERS_RCID_SHIFT) & CBQRI_CONTROL_REGISTERS_RCID_MASK;
    at = (value >> CBQRI_CONTROL_REGISTERS_AT_SHIFT) & CBQRI_CONTROL_REGISTERS_AT_MASK;
    assert(rcid == 3 && at == expected_at);
    if (op == CBQRI_CC_ALLOC_CTL_OP_CONFIG_LIMIT) {
        config_calls++;
        if (fault == CONFIG_BEFORE && config_calls == 1) {
            status = 5;
        } else {
            ctrl->hardware[rcid][at] = ctrl->operand;
        }
        if (fault == CONFIG_AFTER && config_calls == 1)
            status = 5;
    } else {
        assert(op == CBQRI_CC_ALLOC_CTL_OP_READ_LIMIT);
        read_calls++;
        if (fault == READ_FAILURE && read_calls == 1) {
            status = 5;
        } else {
            ctrl->operand = ctrl->hardware[rcid][at];
            if (fault == READ_MISMATCH && read_calls == 1)
                ctrl->operand ^= 1;
        }
    }
    value &= ~((u64)CBQRI_CONTROL_REGISTERS_STATUS_MASK << CBQRI_CONTROL_REGISTERS_STATUS_SHIFT);
    ctrl->control = value | ((u64)status << CBQRI_CONTROL_REGISTERS_STATUS_SHIFT);
}

static int cbqri_wait_busy_flag(struct cbqri_controller *ctrl, int off)
{
    (void)ctrl;
    (void)off;
    return 0;
}
'''

CACHE_TEST = r'''
static void reset(struct cbqri_controller *ctrl, u64 *cache)
{
    struct cbqri_controller_info *info = ctrl->ctrl_info;
    memset(ctrl, 0, sizeof(*ctrl));
    ctrl->ctrl_info = info;
    for (unsigned int i = 0; i < 8; i++) {
        cache[i] = 0xffff;
        ctrl->hardware[i][0] = ctrl->hardware[i][1] = 0xffff;
    }
    fault = NO_FAULT;
    config_calls = read_calls = expected_at = 0;
    is_cdp_l2_enabled = is_cdp_l3_enabled = false;
}

int main(void)
{
    struct cbqri_controller_info info = { .type = 0, .cache.cache_level = 2 };
    struct cbqri_controller ctrl = { .ctrl_info = &info };
    u64 cache[8];
    struct cbqri_resctrl_dom domain = { &ctrl, cache };
    struct cbqri_config cfg = { .cbm = 0xff };
    const char *names[] = { "", "config_before_update", "config_after_update",
                            "read_failure", "readback_mismatch" };
    for (unsigned int i = CONFIG_BEFORE; i <= READ_MISMATCH; i++) {
        reset(&ctrl, cache);
        fault = i;
        assert(cbqri_apply_cache_config(&domain, 3, CDP_NONE, &cfg) == -EIO);
        assert(cache[3] == U64_MAX);
        assert(cbqri_apply_cache_config(&domain, 3, CDP_NONE, &cfg) == 0);
        assert(config_calls == 2 && cache[3] == cfg.cbm);
        assert(ctrl.hardware[3][0] == cfg.cbm);
        printf("CACHE_PASS:%s\n", names[i]);
    }

    reset(&ctrl, cache);
    ctrl.control = (u64)1 << CBQRI_CONTROL_REGISTERS_AT_SHIFT;
    assert(cbqri_apply_cache_config(&domain, 3, CDP_NONE, &cfg) == 0);
    assert(ctrl.hardware[3][0] == 0xff && ctrl.hardware[3][1] == 0xffff);
    puts("CACHE_PASS:disabled_cdp_selects_data");

    reset(&ctrl, cache);
    expected_at = 1;
    is_cdp_l2_enabled = true;
    assert(cbqri_apply_cache_config(&domain, 3, CDP_CODE, &cfg) == 0);
    assert(ctrl.hardware[3][1] == 0xff && ctrl.hardware[3][0] == 0xffff);
    puts("CACHE_PASS:enabled_cdp_selects_code");
    return 0;
}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--linux', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--cc', default='cc')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    qos = (args.linux / 'arch/riscv/kernel/qos/qos_resctrl.c').read_text()
    rqsc = (args.linux / 'drivers/acpi/riscv/rqsc.c').read_text()
    acpi = (args.linux / 'include/acpi/actbl2.h').read_text()
    definitions = []
    for name in ['acpi_table_rqsc_fields_res', 'acpi_table_rqsc_fields']:
        match = re.search(r'(?ms)^struct ' + name + r' \{.*?^\};', acpi)
        if not match:
            raise ValueError(name)
        definitions.append(match.group())
    rqsc_code = COMMON + '\n#pragma pack(push, 1)\n' + '\n'.join(definitions)
    rqsc_code += '\n#pragma pack(pop)\n'
    rqsc_code += function(rqsc, 'rqsc_next_controller') + '\n'
    rqsc_code += function(rqsc, 'rqsc_get_resource') + RQSC_TEST

    functions = '\n'.join(function(qos, name) for name in
                          ['cbqri_set_cbm', 'cbqri_cc_alloc_op', 'cbqri_apply_cache_config'])
    needed = set(re.findall(r'\bCBQRI_\w+\b', functions + CACHE_MOCK + CACHE_TEST))
    needed.discard('CBQRI_CONTROLLER_TYPE_CAPACITY')
    needed.discard('CBQRI_CONTROLLER_TYPE_BANDWIDTH')
    internal = (args.linux / 'arch/riscv/kernel/qos/internal.h').read_text()
    macros = []
    for name in sorted(needed):
        match = re.search(r'(?m)^#define\s+' + name + r'\s+[^\n]+', internal)
        if not match:
            raise ValueError(name)
        macros.append(match.group())
    cache_code = COMMON + '\n' + '\n'.join(macros) + CACHE_MOCK + functions + CACHE_TEST
    results = []
    for name, code, count, prefix in [('rqsc', rqsc_code, 12, 'RQSC_PASS:'),
                                       ('capacity', cache_code, 6, 'CACHE_PASS:')]:
        source = args.output / (name + '.c')
        binary = args.output / name
        source.write_text(code)
        build = subprocess.run([args.cc, '-std=gnu11', '-O2', '-Wall', '-Wextra',
                                '-Werror', '-Wno-sign-compare',
                                str(source), '-o', str(binary)],
                               text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (args.output / (name + '-build.log')).write_text(build.stdout)
        if build.returncode:
            raise RuntimeError(build.stdout)
        run = subprocess.run([str(binary)], text=True, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        (args.output / (name + '.log')).write_text(run.stdout)
        print(run.stdout, end='', flush=True)
        if run.returncode or run.stdout.count(prefix) != count:
            raise RuntimeError(name + ' failed')
        results.append(f'{name}: {count}/{count} PASS')
    print('\n'.join(results))
    (args.output / 'summary.log').write_text('\n'.join(results) + '\n')


if __name__ == '__main__':
    main()
