/*
 * gw_inspect.c — 边缘网关巡检程序（候选 gw-inspect-v1-stable）
 *
 * 版本: 1.0.0  (stable)
 * 目标: Debian 11 (glibc 2.31 / GCC 10) 与 Debian 12 (glibc 2.36 / GCC 12)
 *
 * 输入协议 (gw-inspect/1, 经 stdin 传入巡检样例):
 *   每行一个 key=value，空行与 # 开头的注释行忽略:
 *     node=<网关标识>
 *     cpu_pct=<0..100>      CPU 使用率
 *     mem_pct=<0..100>      内存使用率
 *     disk_pct=<0..100>     根分区使用率
 *     temp_c=<摄氏度>       核心温度
 *     agent_running=<0|1>  巡检代理进程是否存活
 *
 * 输出协议:
 *   逐项 CHECK 行 + 末尾 SUMMARY 行;
 *   退出码: 0 = 巡检结论 PASS（无 FAIL 项, WARN 不阻断）
 *           1 = 巡检结论 FAIL（存在超阈值项或代理未运行/指标缺失）
 *           2 = 样例输入格式错误（数值无法解析等）
 *
 * 本候选只使用 C11 与长期稳定的 libc 接口,
 * 不依赖任何新版本 glibc 符号, 以便在 Debian 11/12 上都能编译运行。
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>

#define CANDIDATE_ID   "gw-inspect-v1-stable"
#define CANDIDATE_VER  "1.0.0"

/* 巡检阈值策略（边缘网关经验值） */
#define CPU_WARN   85.0
#define CPU_FAIL   95.0
#define MEM_WARN   85.0
#define MEM_FAIL   95.0
#define DISK_WARN  90.0
#define DISK_FAIL  95.0
#define TEMP_WARN  75.0
#define TEMP_FAIL  85.0

typedef enum { ST_OK = 0, ST_WARN = 1, ST_FAIL = 2 } status_t;

static const char *status_name(status_t s)
{
    switch (s) {
        case ST_OK:   return "OK";
        case ST_WARN: return "WARN";
        case ST_FAIL: return "FAIL";
    }
    return "?";
}

/* 解析 double；失败返回 0 并把 *ok 置 0 */
static double parse_double(const char *raw, int *ok)
{
    char *end = NULL;
    double v;

    errno = 0;
    v = strtod(raw, &end);
    if (ok != NULL) {
        *ok = (end != raw && end != NULL && *end == '\0' && errno != ERANGE);
    }
    return v;
}

static long parse_long(const char *raw, int *ok)
{
    char *end = NULL;
    long v;

    errno = 0;
    v = strtol(raw, &end, 10);
    if (ok != NULL) {
        *ok = (end != raw && end != NULL && *end == '\0' && errno != ERANGE);
    }
    return v;
}

/* 数值指标分级：达到 fail 阈值为 FAIL，达到 warn 为 WARN，否则 OK */
static status_t classify(double value, double warn, double fail)
{
    if (value >= fail) {
        return ST_FAIL;
    }
    if (value >= warn) {
        return ST_WARN;
    }
    return ST_OK;
}

int main(void)
{
    char line[1024];
    char node[128] = "unknown";

    double cpu_pct = 0.0, mem_pct = 0.0, disk_pct = 0.0, temp_c = 0.0;
    long agent_running = 0;
    int have_cpu = 0, have_mem = 0, have_disk = 0, have_temp = 0, have_agent = 0;

    int n_ok = 0, n_warn = 0, n_fail = 0, n_checks = 0;
    int input_error = 0;

    printf("GW-INSPECT candidate=%s version=%s protocol=gw-inspect/1\n",
           CANDIDATE_ID, CANDIDATE_VER);

    while (fgets(line, sizeof(line), stdin) != NULL) {
        char *eq;
        char *key;
        char *raw;
        size_t len;

        /* 去掉行尾换行/回车 */
        len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
            line[--len] = '\0';
        }
        if (line[0] == '\0' || line[0] == '#') {
            continue;
        }

        eq = strchr(line, '=');
        if (eq == NULL) {
            fprintf(stderr, "gw_inspect: malformed line (no '='): %s\n", line);
            input_error = 1;
            break;
        }
        *eq = '\0';
        key = line;
        raw = eq + 1;

        if (strcmp(key, "node") == 0) {
            snprintf(node, sizeof(node), "%s", raw);
        } else if (strcmp(key, "cpu_pct") == 0) {
            int ok = 0;
            cpu_pct = parse_double(raw, &ok);
            if (!ok) {
                fprintf(stderr, "gw_inspect: invalid numeric value for cpu_pct: '%s'\n", raw);
                input_error = 1;
                break;
            }
            have_cpu = 1;
        } else if (strcmp(key, "mem_pct") == 0) {
            int ok = 0;
            mem_pct = parse_double(raw, &ok);
            if (!ok) {
                fprintf(stderr, "gw_inspect: invalid numeric value for mem_pct: '%s'\n", raw);
                input_error = 1;
                break;
            }
            have_mem = 1;
        } else if (strcmp(key, "disk_pct") == 0) {
            int ok = 0;
            disk_pct = parse_double(raw, &ok);
            if (!ok) {
                fprintf(stderr, "gw_inspect: invalid numeric value for disk_pct: '%s'\n", raw);
                input_error = 1;
                break;
            }
            have_disk = 1;
        } else if (strcmp(key, "temp_c") == 0) {
            int ok = 0;
            temp_c = parse_double(raw, &ok);
            if (!ok) {
                fprintf(stderr, "gw_inspect: invalid numeric value for temp_c: '%s'\n", raw);
                input_error = 1;
                break;
            }
            have_temp = 1;
        } else if (strcmp(key, "agent_running") == 0) {
            int ok = 0;
            agent_running = parse_long(raw, &ok);
            if (!ok || (agent_running != 0 && agent_running != 1)) {
                fprintf(stderr, "gw_inspect: invalid agent_running value: '%s' (want 0 or 1)\n", raw);
                input_error = 1;
                break;
            }
            have_agent = 1;
        }
        /* 未知键忽略，保证前向兼容 */
    }

    if (input_error) {
        printf("SUMMARY node=%s checks=0 ok=0 warn=0 fail=0 VERDICT=ERROR\n", node);
        return 2;
    }

    printf("CHECK node %s OK\n", node);
    n_checks++;
    n_ok++;

    /* 逐项检查；缺失指标按 FAIL 处理（巡检数据不完整） */
    if (!have_cpu) {
        printf("CHECK cpu_pct missing FAIL threshold warn>=%.0f fail>=%.0f\n", CPU_WARN, CPU_FAIL);
        n_checks++; n_fail++;
    } else {
        status_t st = classify(cpu_pct, CPU_WARN, CPU_FAIL);
        printf("CHECK cpu_pct %.2f %s threshold warn>=%.0f fail>=%.0f\n",
               cpu_pct, status_name(st), CPU_WARN, CPU_FAIL);
        n_checks++;
        if (st == ST_OK) { n_ok++; } else if (st == ST_WARN) { n_warn++; } else { n_fail++; }
    }

    if (!have_mem) {
        printf("CHECK mem_pct missing FAIL threshold warn>=%.0f fail>=%.0f\n", MEM_WARN, MEM_FAIL);
        n_checks++; n_fail++;
    } else {
        status_t st = classify(mem_pct, MEM_WARN, MEM_FAIL);
        printf("CHECK mem_pct %.2f %s threshold warn>=%.0f fail>=%.0f\n",
               mem_pct, status_name(st), MEM_WARN, MEM_FAIL);
        n_checks++;
        if (st == ST_OK) { n_ok++; } else if (st == ST_WARN) { n_warn++; } else { n_fail++; }
    }

    if (!have_disk) {
        printf("CHECK disk_pct missing FAIL threshold warn>=%.0f fail>=%.0f\n", DISK_WARN, DISK_FAIL);
        n_checks++; n_fail++;
    } else {
        status_t st = classify(disk_pct, DISK_WARN, DISK_FAIL);
        printf("CHECK disk_pct %.2f %s threshold warn>=%.0f fail>=%.0f\n",
               disk_pct, status_name(st), DISK_WARN, DISK_FAIL);
        n_checks++;
        if (st == ST_OK) { n_ok++; } else if (st == ST_WARN) { n_warn++; } else { n_fail++; }
    }

    if (!have_temp) {
        printf("CHECK temp_c missing FAIL threshold warn>=%.0f fail>=%.0f\n", TEMP_WARN, TEMP_FAIL);
        n_checks++; n_fail++;
    } else {
        status_t st = classify(temp_c, TEMP_WARN, TEMP_FAIL);
        printf("CHECK temp_c %.2f %s threshold warn>=%.0f fail>=%.0f\n",
               temp_c, status_name(st), TEMP_WARN, TEMP_FAIL);
        n_checks++;
        if (st == ST_OK) { n_ok++; } else if (st == ST_WARN) { n_warn++; } else { n_fail++; }
    }

    if (!have_agent) {
        printf("CHECK agent_running missing FAIL (agent process not reported)\n");
        n_checks++; n_fail++;
    } else if (agent_running == 1) {
        printf("CHECK agent_running 1 OK\n");
        n_checks++; n_ok++;
    } else {
        printf("CHECK agent_running 0 FAIL (inspection agent is down)\n");
        n_checks++; n_fail++;
    }

    printf("SUMMARY node=%s checks=%d ok=%d warn=%d fail=%d VERDICT=%s\n",
           node, n_checks, n_ok, n_warn, n_fail,
           (n_fail > 0) ? "FAIL" : "PASS");

    return (n_fail > 0) ? 1 : 0;
}
