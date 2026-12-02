/*
 * gw_inspect.c — 边缘网关巡检程序（候选 gw-inspect-v2-pidfd）
 *
 * 版本: 2.1.0  (new-feature)
 *
 * 这是巡检程序的“新版”候选：在 v1 的指标检查能力之外，启动时使用
 * pidfd_open() 取得自身进程的 pidfd，用于后续对巡检代理进程做
 * 无 PID 复用风险的存活探测（pidfd 是本版本引入的可靠性增强）。
 *
 * 可移植性说明（本候选故意保留的跨版本差异，供双 Debian 试跑判定）:
 *   pidfd_open() 的 glibc 包装与 <sys/pidfd.h> 从 glibc 2.36 才提供。
 *   - Debian 12 bookworm: glibc 2.36 + GCC 12 → 头文件/符号齐全，编译运行通过；
 *   - Debian 11 bullseye: glibc 2.31 + GCC 10  → 没有 <sys/pidfd.h>，
 *     编译在预处理阶段即失败（fatal error: sys/pidfd.h: No such file or directory）。
 *   因此同一候选在 Debian 11 一侧判定不兼容，平台应拒绝放行下载。
 *
 * 输入/输出协议与 gw-inspect/1 完全一致（见 candidates/samples.json），
 * 额外多一行 FEATURE 诊断输出，不影响既有 CHECK/SUMMARY 判定。
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <unistd.h>
#include <sys/pidfd.h>   /* 仅 glibc >= 2.36 (Debian 12) 提供；Debian 11 缺失 */

#define CANDIDATE_ID   "gw-inspect-v2-pidfd"
#define CANDIDATE_VER  "2.1.0"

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

static double parse_double(const char *raw, int *ok)
{
    char *end = NULL;
    double v = strtod(raw, &end);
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

/* 新版特性：用 pidfd_open 探测自身进程描述符可用性。
 * 返回 1 表示 pidfd 能力可用，0 表示不可用（不阻断巡检主流程）。 */
static int probe_pidfd(void)
{
    int fd = pidfd_open(getpid(), 0);
    if (fd < 0) {
        printf("FEATURE pidfd_open=unavailable errno=%d (%s)\n", errno, strerror(errno));
        return 0;
    }
    printf("FEATURE pidfd_open=ok fd=%d\n", fd);
    close(fd);
    return 1;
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

    /* 新增的 pidfd 能力探测（在解析样例前执行） */
    probe_pidfd();

    while (fgets(line, sizeof(line), stdin) != NULL) {
        char *eq;
        char *key;
        char *raw;
        size_t len;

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
    }

    if (input_error) {
        printf("SUMMARY node=%s checks=0 ok=0 warn=0 fail=0 VERDICT=ERROR\n", node);
        return 2;
    }

    printf("CHECK node %s OK\n", node);
    n_checks++; n_ok++;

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
