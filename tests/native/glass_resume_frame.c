#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <assert.h>
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES2/gl2.h>

#ifndef EGL_PLATFORM_SURFACELESS_MESA
#define EGL_PLATFORM_SURFACELESS_MESA 0x31DD
#endif
#ifndef EGL_EXT_platform_base
typedef EGLDisplay (EGLAPIENTRYP PFNEGLGETPLATFORMDISPLAYEXTPROC)(
    EGLenum platform, void *native_display, const EGLint *attrib_list);
#endif

static const char *test_runtime;
static GLuint test_program, test_bg_program, test_base, test_barrier, test_diffuse;
static GLint test_bg_unicol_loc = -1;
static unsigned long long test_now = 1000000000ULL;
static unsigned test_step;
static unsigned char test_initial_center[4];
static GLuint separate_read;
static const char *test_mode = "1080p60hz";
static EGLBoolean fail_swap(EGLDisplay display, EGLSurface surface) {
    (void)display;
    (void)surface;
    return EGL_FALSE;
}
static FILE *test_fopen(const char *path, const char *mode) {
    if (strcmp(path, "/sys/class/display/mode") == 0)
        return fmemopen((void *)test_mode, strlen(test_mode), "r");
    char target[4096];
    const char prefix[] = "/run/bobbi-glass/";
    if (strncmp(path, prefix, sizeof(prefix) - 1) == 0) {
        snprintf(target, sizeof(target), "%s/%s", test_runtime, path + sizeof(prefix) - 1);
        path = target;
    }
    return fopen(path, mode);
}
static int test_rename(const char *from, const char *to) {
    char source[4096], target[4096];
    snprintf(source, sizeof(source), "%s/%s", test_runtime, strrchr(from, '/') + 1);
    snprintf(target, sizeof(target), "%s/%s", test_runtime, strrchr(to, '/') + 1);
    return rename(source, target);
}
static int test_clock_gettime(clockid_t clock, struct timespec *ts) {
    if (clock != CLOCK_MONOTONIC && clock != CLOCK_MONOTONIC_RAW) return clock_gettime(clock, ts);
    unsigned long long now = test_now;
    if (clock == CLOCK_MONOTONIC)
        now += 2000000000ULL; /* A different epoch from MONOTONIC_RAW. */
    else
        test_now += test_step;
    ts->tv_sec = now / 1000000000ULL;
    ts->tv_nsec = now % 1000000000ULL;
    return 0;
}
#define fopen test_fopen
#define rename test_rename
#define clock_gettime test_clock_gettime
#ifndef RENDERER_SOURCE
#define RENDERER_SOURCE "../../ui/liquid_glass/bobbi_liquid_glass_gles2.c"
#endif
#include RENDERER_SOURCE
#undef fopen
#undef rename
#undef clock_gettime

static FILE *start_swap_trace(const char *mode) {
    char dir[] = "/dev/shm/bobbi-trace-XXXXXX", file[128];
    assert(mkdtemp(dir));
    snprintf(file, sizeof(file), "%s/swaps-%d.csv", dir, (int)getpid());
    unsetenv("BOBBI_GLASS_TRACE");
    open_swap_trace(dir);
    assert(g_trace.fd == -1 && access(file, F_OK) != 0);
    setenv("BOBBI_GLASS_TRACE", mode, 1);
    struct statfs fs;
    if (statfs(test_runtime, &fs) == 0 && fs.f_type != TMPFS_MAGIC) {
        open_swap_trace(test_runtime);
        assert(g_trace.fd == -1);
    }
    int stale = open(file, O_WRONLY | O_CREAT | O_EXCL, 0600);
    assert(stale >= 0 && write(stale, "old", 3) == 3);
    open_swap_trace(dir);
    struct stat st;
    assert(g_trace.fd == -1 && stat(file, &st) == 0 && st.st_size == 3);
    assert(close(stale) == 0 && unlink(file) == 0);
    open_swap_trace(dir);
    assert(g_trace.fd >= 0 && (fcntl(g_trace.fd, F_GETFD) & FD_CLOEXEC));
    assert(fstat(g_trace.fd, &st) == 0 && (st.st_mode & 0777) == 0600);
    FILE *input = fopen(file, "r");
    assert(input && unlink(file) == 0 && rmdir(dir) == 0);
    unsetenv("BOBBI_GLASS_TRACE");
    return input;
}

static void verify_swap_trace(FILE *input) {
    char line[512], target[4096];
    snprintf(target, sizeof(target), "%s/swaps.csv", test_runtime);
    FILE *copy = fopen(target, "w");
    assert(copy && fgets(line, sizeof(line), input));
    assert(strcmp(line, "pid,seq,monotonic_ns,ok,quads,slots,period_ns,surface,"
                        "runs0,hits0,submit_ns0,runs1,hits1,submit_ns1,"
                        "runs2,hits2,submit_ns2,runs3,hits3,submit_ns3\n") == 0);
    fputs(line, copy);
    unsigned rows = 0, failed = 0;
    uint64_t previous = 0, runs = 0, hits = 0, ns = 0;
    int slow = 0, fast = 0, classic = 0, sixty = 0, cinema = 0, unknown = 0;
    while (fgets(line, sizeof(line), input)) {
        fputs(line, copy);
        uint64_t field[20];
        char *p = line;
        for (int i = 0; i < 20; ++i) {
            char *end;
            field[i] = strtoull(p, &end, 10);
            assert(end > p && *end == (i == 19 ? '\n' : ','));
            p = end + 1;
        }
        assert(field[0] == (unsigned)getpid() && field[1] == ++rows);
        assert(field[2] > previous);
        if (rows == 1) assert(field[2] == 3000000000ULL);
        slow |= field[2] - previous == 125000000;
        fast |= field[2] - previous == 100000;
        previous = field[2];
        if (!field[3]) {
            assert(field[7] == 2 && field[4] == 1 && field[5] == 8);
            failed++;
        } else if (rows == g_trace.rows) {
            assert(field[7] == 4 && field[5] == 2); /* New EGLContext. */
        } else {
            assert(field[7] == (failed ? 3 : 1));
        }
        classic |= field[3] && !field[4] && !field[5];
        sixty |= field[6] == 16666667;
        cinema |= field[6] == 41666667;
        unknown |= field[6] == 0;
        for (int s = 0; s < MAX_SLOTS; ++s) {
            /* The sum alone could hide a wrapped negative delta. */
            assert(field[8 + 3*s] <= g_gpu.slots[s].runs);
            assert(field[9 + 3*s] <= g_gpu.slots[s].hits);
            assert(field[10 + 3*s] <= g_gpu.slots[s].submitNs);
            runs += field[8 + 3*s];
            hits += field[9 + 3*s];
            ns += field[10 + 3*s];
        }
        if (field[5] == 1) assert(field[8] == 1 && field[10] == 1234 && !field[13]);
        if (field[5] == 2) assert(field[11] == 1 && field[13] == 4321 && !field[10]);
    }
    assert(rows == g_trace.rows && rows > 1000 && failed == 1);
    assert(rows == g_stats.totalSwaps + g_stats.failedSwaps);
    assert(slow && fast && classic && sixty && cinema && unknown);
    assert(runs == g_stats.blurRuns && hits == g_stats.blurCacheHits);
    assert(ns == g_stats.captureTimeNsTotal && ns == 1234 + 2 * 4321);
    fclose(input);
    fclose(copy);
    close(g_trace.fd);
    g_trace.fd = -1;
}

static void cadence_frame(EGLDisplay display, EGLSurface surface, uint64_t delta) {
    test_now += delta;
    g_stats.glassDrawsCurFrame = 1;
    g_stats.drawnSlots = 8;
    assert(eglSwapBuffers(display, surface));
}

static void reject_blit(GLint x, GLint y, GLint w, GLint h,
                        GLint u, GLint v, GLint a, GLint b, GLbitfield mask, GLenum filter) {
    (void)x; (void)y; (void)w; (void)h; (void)u; (void)v; (void)a; (void)b; (void)mask; (void)filter;
    real_glEnable(0xFFFF); /* induce GL_INVALID_ENUM for the capability probe */
}
static void mode_file(int enabled) {
    FILE *f = test_fopen("/run/bobbi-glass/mode", "w");
    assert(f);
    fprintf(f, "%d\n", enabled);
    fclose(f);
}
static void snapshot_stats(const char *phase) {
    char target[4096];
    snprintf(target, sizeof(target), "%s/%s-stats.json", test_runtime, phase);
    FILE *source = test_fopen("/run/bobbi-glass/stats.json", "r");
    FILE *copy = fopen(target, "w");
    assert(source && copy);
    int c;
    while ((c = fgetc(source)) != EOF) fputc(c, copy);
    fclose(source);
    fclose(copy);
}
static int draw_frame(EGLDisplay display, EGLSurface surface, const char *phase) {
    static const float quad[][2] = {{60, 40}, {260, 40}, {60, 200}, {260, 200}};
    static const unsigned short indices[] = {0, 1, 2, 2, 1, 3};
    glClearColor(0.15f, 0.35f, 0.70f, 1);
    glClear(GL_COLOR_BUFFER_BIT);
    glEnable(GL_SCISSOR_TEST);
    glScissor(0, 0, 160, 240);
    glClearColor(0.80f, 0.30f, 0.15f, 1);
    glClear(GL_COLOR_BUFFER_BIT);
    glDisable(GL_SCISSOR_TEST);
    /* Match CGUITextureGLES::Begin/End: bind base, enable shader, then
     * bind diffuse, submit client vertices, draw, and disable shader. */
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, test_barrier);
    glUseProgram(test_program);
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, quad);
    glEnableVertexAttribArray(0);
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, indices);
    glUseProgram(0);
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, test_base);
    glUseProgram(test_program);
    glActiveTexture(GL_TEXTURE1);
    glBindTexture(GL_TEXTURE_2D, test_diffuse);
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, quad);
    int before = g_stats.glassDrawsCurFrame;
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, indices);
    int drawn = g_stats.glassDrawsCurFrame > before;
    GLint restored;
    glGetIntegerv(GL_CURRENT_PROGRAM, &restored);
    assert((GLuint)restored == test_program);
    glGetIntegerv(GL_FRAMEBUFFER_BINDING, &restored);
    assert(restored == 0);
    glGetIntegerv(GL_TEXTURE_BINDING_2D, &restored);
    assert((GLuint)restored == test_diffuse);
    glActiveTexture(GL_TEXTURE0);
    glDisableVertexAttribArray(0);
    glUseProgram(0);
    GLenum error = glGetError();
    assert(error == GL_NO_ERROR);
    unsigned char center[4];
    glReadPixels(160, 120, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, center);
    assert(glGetError() == GL_NO_ERROR);
    assert(center[0] + center[1] + center[2] > 30 && center[3] == 255);
    if (strcmp(phase, "initial") == 0)
        memcpy(test_initial_center, center, sizeof(center));
    if (drawn && strcmp(phase, "first-resume-frame") == 0)
        assert(memcmp(test_initial_center, center, sizeof(center)) == 0);
    assert(eglSwapBuffers(display, surface));
    snapshot_stats(phase);
    printf("{\"phase\":\"%s\",\"enabled\":%d,\"drawn\":%d,\"swaps\":%llu,"
           "\"quads\":%d,\"blur_runs\":%llu,\"blur_cache_hits\":%llu,\"gl_error\":%u,\"center\":[%u,%u,%u,%u]}\n",
           phase, g_runtimeEnabled, drawn, (unsigned long long)g_stats.totalSwaps,
           g_stats.glassDrawsLastFrame, (unsigned long long)g_stats.blurRuns,
           (unsigned long long)g_stats.blurCacheHits, error,
           center[0], center[1], center[2], center[3]);
    fflush(stdout);
    return drawn;
}
static GLuint background_program(const char *fragment) {
    return link_program_2attr(
        "#version 100\nattribute vec2 m_attrpos; void main() {"
        "gl_Position = vec4(m_attrpos.x/159.5-1.0, 1.0-m_attrpos.y/119.5, 0.0, 1.0);}",
        fragment, "m_attrpos", "a_uv");
}

static void draw_background(GLuint program, GLint location, float r, float g, float b, float a) {
    static const float bg_quad[][2] = {{0, 0}, {320, 0}, {0, 240}, {320, 240}};
    static const unsigned short indices[] = {0, 1, 2, 2, 1, 3};
    glUseProgram(program);
    glUniform4f(location, r, g, b, a);
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, bg_quad);
    glEnableVertexAttribArray(0);
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, indices);
    glUseProgram(0);
}

static int draw_tinted_frame(EGLDisplay display, EGLSurface surface, const char *phase,
                             float r, float g, float b, float a, unsigned char out_center[4]) {
    static const float quad[][2] = {{60, 40}, {260, 40}, {60, 200}, {260, 200}};
    static const unsigned short indices[] = {0, 1, 2, 2, 1, 3};
    glClearColor(0.0f, 0.0f, 0.0f, 1.0f);
    glClear(GL_COLOR_BUFFER_BIT);
    /* Hold geometry, texture, epoch and program constant while the uniform
     * changes color or opacity. */
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, test_base);
    draw_background(test_bg_program, test_bg_unicol_loc, r, g, b, a);
    /* Barrier capture + glass draw in CGUITextureGLES::Begin/End order. */
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, test_barrier);
    glUseProgram(test_program);
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, quad);
    glEnableVertexAttribArray(0);
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, indices);
    glUseProgram(0);
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, test_base);
    glUseProgram(test_program);
    glActiveTexture(GL_TEXTURE1);
    glBindTexture(GL_TEXTURE_2D, test_diffuse);
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, quad);
    int before = g_stats.glassDrawsCurFrame;
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, indices);
    int drawn = g_stats.glassDrawsCurFrame > before;
    GLint restored;
    glGetIntegerv(GL_CURRENT_PROGRAM, &restored);
    assert((GLuint)restored == test_program);
    glGetIntegerv(GL_FRAMEBUFFER_BINDING, &restored);
    assert(restored == 0);
    glGetIntegerv(GL_TEXTURE_BINDING_2D, &restored);
    assert((GLuint)restored == test_diffuse);
    glActiveTexture(GL_TEXTURE0);
    glDisableVertexAttribArray(0);
    glUseProgram(0);
    GLenum error = glGetError();
    assert(error == GL_NO_ERROR);
    if (separate_read) {
        glGetIntegerv(0x8CAA /* GL_READ_FRAMEBUFFER_BINDING */, &restored);
        assert((GLuint)restored == separate_read);
        glBindFramebuffer(GL_READ_FRAMEBUFFER, 0);
    }
    glReadPixels(160, 120, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, out_center);
    assert(glGetError() == GL_NO_ERROR);
    assert(out_center[3] == 255);
    assert(eglSwapBuffers(display, surface));
    snapshot_stats(phase);
    printf("{\"phase\":\"%s\",\"enabled\":%d,\"drawn\":%d,\"swaps\":%llu,"
           "\"quads\":%d,\"blur_runs\":%llu,\"blur_cache_hits\":%llu,\"reason\":\"%s\","
           "\"gl_error\":%u,\"center\":[%u,%u,%u,%u]}\n",
           phase, g_runtimeEnabled, drawn, (unsigned long long)g_stats.totalSwaps,
           g_stats.glassDrawsLastFrame, (unsigned long long)g_stats.blurRuns,
           (unsigned long long)g_stats.blurCacheHits, g_gpu.slots[3].lastReason, error,
           out_center[0], out_center[1], out_center[2], out_center[3]);
    fflush(stdout);
    return drawn;
}
static void home_quad(GLuint program, GLuint base, GLuint diffuse, float x, float y, float w, float h) {
    const float quad[][2] = {{x,y}, {x+w,y}, {x,y+h}, {x+w,y+h}};
    const unsigned short indices[] = {0,1,2,2,1,3};
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, base);
    glUseProgram(program);
    if (diffuse) {
        glActiveTexture(GL_TEXTURE1);
        glBindTexture(GL_TEXTURE_2D, diffuse);
    }
    glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, quad);
    glEnableVertexAttribArray(0);
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, indices);
    glDisableVertexAttribArray(0);
    glActiveTexture(GL_TEXTURE0);
    glUseProgram(0);
}

static void test_unsupported_poses(GLuint program, GLuint pill) {
    uint64_t fallbacks = g_gpu.slots[0].boundsFallbacks;
    int draws = g_stats.glassDrawsCurFrame;
    /* An element in the seam, then two whole-UI zooms around screen centre.
     * The wide top bar and shifted dots each lose their sampling halo. */
    home_quad(program, test_base, test_diffuse, 324, 240, 66, 66);
    tls_hasMatrix = 1;
    tls_model[0] = tls_model[5] = .98f;
    tls_model[12] = .02f * 960;
    tls_model[13] = .02f * 540;
    home_quad(program, test_base, pill, 80, 54, 1416, 76);
    tls_model[0] = tls_model[5] = 1.05f;
    tls_model[12] = -.05f * 960;
    tls_model[13] = -.05f * 540;
    home_quad(program, test_base, test_diffuse, 857, 853, 206, 28);
    tls_model[0] = tls_model[5] = 1.0f;
    tls_model[12] = tls_model[13] = 0;
    tls_hasMatrix = 0;
    assert(g_stats.glassDrawsCurFrame == draws);
    assert(g_gpu.slots[0].boundsFallbacks == fallbacks + 3);
}

enum { MARKER = 1, LENS = 2, COMPLETE = MARKER | LENS };
typedef struct {
    unsigned char center[4], left[4];
    unsigned quads, runs, hits;
} Frame;

static void clear_backdrop(int blue) {
    glClearColor(blue ? .10f : .90f, .12f, blue ? .92f : .10f, 1.f);
    glClear(GL_COLOR_BUFFER_BIT);
}

static Frame present_frame(EGLDisplay display, EGLSurface surface, const char *name, int flags) {
    Frame f = {0};
    test_now += 16666667;
    uint64_t runs = g_stats.blurRuns, hits = g_stats.blurCacheHits;
    if (flags & MARKER) home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
    if (flags & LENS) home_quad(test_program, test_base, test_diffuse, 60, 40, 200, 160);
    glReadPixels(160, 120, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, f.center);
    glReadPixels(100, 120, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, f.left);
    assert(glGetError() == GL_NO_ERROR && eglSwapBuffers(display, surface));
    assert(!tls_armedSlots && !tls_navFromHero);
    f.quads = g_stats.glassDrawsLastFrame;
    f.runs = g_stats.blurRuns - runs;
    f.hits = g_stats.blurCacheHits - hits;
    assert(g_stats.presentedSlots == (f.quads ? 8u : 0u));
    printf("{\"phase\":\"%s\",\"center\":[%u,%u,%u,%u],\"left\":[%u,%u,%u,%u],"
           "\"quads\":%u,\"runs\":%u,\"hits\":%u}\n", name,
           f.center[0], f.center[1], f.center[2], f.center[3],
           f.left[0], f.left[1], f.left[2], f.left[3],
           f.quads, f.runs, f.hits);
    fflush(stdout);
    return f;
}

static void test_marker_trace(FILE *trace) {
    char row[600];
    assert(fgets(row, sizeof(row), trace) && strstr(row, "submit_ns3,barriers,requests,unarmed,fallbacks\n"));
    const char *expected[] = {"8,8,0,0\n", "8,8,0,0\n", "0,8,8,8\n", "0,0,0,0\n", "8,8,8,8\n"};
    for (unsigned i = 0; i < sizeof(expected)/sizeof(*expected); ++i) {
        assert(fgets(row, sizeof(row), trace));
        char *p = row;
        for (int field = 0; field < 20; ++field) {
            p = strchr(p, ',');
            assert(p);
            ++p;
        }
        assert(!strcmp(p,expected[i]));
    }
    fclose(trace);
    stop_swap_trace();
}

static PFN_glGetUniformLocation original_uniform;
static unsigned unicol_queries;

static GLint count_unicol(GLuint program, const GLchar *name) {
    if (!strcmp(name, "m_unicol")) ++unicol_queries;
    return original_uniform(program, name);
}

static void test_shared_uniform(EGLDisplay display, EGLSurface surface) {
    /* Reuse Kodi's original location after switching to a shared context.
     * Only an actual change may cause another blur. No caller re-query. */
    glEnable(GL_BLEND);
    glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE_MINUS_DST_ALPHA, GL_ONE);
    unsigned char pixel[3][4];
    for (int i = 0; i < 3; ++i) {
        uint64_t runs = g_stats.blurRuns, hits = g_stats.blurCacheHits;
        test_now += 16666667;
        assert(draw_tinted_frame(display, surface, "shared-fade", .9f, .1f, .1f,
                                 i ? 4.f/9 : 1.f/9, pixel[i]));
        assert(g_stats.blurRuns == runs + (i != 2));
        assert(g_stats.blurCacheHits == hits + (i == 2));
    }
    assert(pixel[1][0] > pixel[0][0] + 30 && !memcmp(pixel[1], pixel[2], 4));
    assert(unicol_queries == 1);
    glDisable(GL_BLEND);
}

static void test_unrelated_uniform(EGLDisplay display, EGLConfig config, EGLSurface surface,
                                   EGLContext context) {
    /* A temporary detach preserves the program binding and known location. */
    glUseProgram(test_bg_program);
    assert(eglMakeCurrent(display, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT));
    assert(eglMakeCurrent(display, surface, surface, context));
    glUniform4f(test_bg_unicol_loc, .2f, .2f, .2f, .5f);
    assert(tls_unicol[3] == .5f && unicol_queries == 1);
    glUseProgram(0);
    EGLint version[] = {EGL_CONTEXT_CLIENT_VERSION, g_gpu.isGles3 ? 3 : 2, EGL_NONE};
    EGLContext other = eglCreateContext(display, config, EGL_NO_CONTEXT, version);
    assert(other != EGL_NO_CONTEXT && eglMakeCurrent(display, surface, surface, other));
    /* Repeat the two links in Mesa's fresh namespace to collide with the old
     * program and location, but this vec4 has a completely different name. */
    const char *fragment = "#version 100\nprecision mediump float; uniform vec4 unrelated;"
                           "void main(){gl_FragColor=unrelated;}";
    assert(background_program(fragment));
    GLuint program = background_program(fragment);
    GLint location = glGetUniformLocation(program, "unrelated");
    assert(program == test_bg_program && location == test_bg_unicol_loc);
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, 0);
    glUseProgram(program);
    glUniform4f(-1, .2f, .2f, .2f, .2f);
    assert(unicol_queries == 1);
    for (int i = 0; i < 2; ++i) {
        clear_backdrop(0);
        draw_background(program, location, .1f, .2f, .3f, .4f);
        assert(tls_scene[0].untracked && tls_unicol[3] == 1.f);
        assert(unicol_queries == 2 && glGetError() == GL_NO_ERROR);
    }
    real_glGetUniformLocation = original_uniform;
    assert(eglMakeCurrent(display, surface, surface, context));
    assert(eglDestroyContext(display, other));
}

static void test_backdrop_identity(EGLDisplay display, EGLConfig config, EGLSurface surface,
                                   EGLContext context) {
    BobbiTag barrier = {.kind = TAG_BARRIER, .slot = 7};
    BobbiTag glass = {.kind = TAG_GLASS, .slot = 3, .shapeOrRoi = 24,
        .bevelPx = 6, .refractPx = 5, .rimClarity = 80, .tintAlpha = 70,
        .specStrength = 50, .vibrancy = 70};
    register_tag(test_barrier, &barrier);
    register_tag(test_diffuse, &glass);
    glViewport(0, 0, 320, 240);
    glDisable(GL_BLEND);
    test_shared_uniform(display, surface);
    test_unrelated_uniform(display, config, surface, context);
    FILE *trace = start_swap_trace("markers");
    clear_backdrop(0);
    Frame red = present_frame(display, surface, "clear-red", COMPLETE);
    assert(red.runs == 1 && red.quads == 1 && red.center[0] > red.center[2] + 40);
    clear_backdrop(0);
    Frame same = present_frame(display, surface, "clear-repeat", COMPLETE);
    assert(same.hits == 1 && !same.runs && !memcmp(same.center, red.center, 4));
    clear_backdrop(1);
    Frame missing = present_frame(display, surface, "missing-marker", LENS);
    assert(!missing.quads && !missing.runs && !missing.hits && missing.center[0] < 50);
    Frame empty = present_frame(display, surface, "no-draw", 0);
    assert(!empty.quads && !empty.runs && !empty.hits && !memcmp(empty.center, missing.center, 4));
    Frame noScene = present_frame(display, surface, "marker-without-background", COMPLETE);
    assert(!noScene.quads && !noScene.runs && !noScene.hits);
    test_marker_trace(trace);

    clear_backdrop(0);
    red = present_frame(display, surface, "full-red", COMPLETE);
    assert(red.runs == 1 && !red.hits);
    clear_backdrop(1);
    Frame blue = present_frame(display, surface, "clear-blue", COMPLETE);
    assert(blue.quads == 1 && blue.runs == 1 && blue.center[2] > blue.center[0] + 40);
    clear_backdrop(0);
    glColorMask(GL_FALSE, GL_TRUE, GL_TRUE, GL_TRUE);
    clear_backdrop(1);
    glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
    Frame masked = present_frame(display, surface, "masked-clear", COMPLETE);
    assert(masked.runs == 1 && masked.center[0] > 120 && masked.center[2] > 120);
    clear_backdrop(1);
    Frame unmasked = present_frame(display, surface, "unmasked-clear", COMPLETE);
    assert(unmasked.runs == 1 && !memcmp(unmasked.center, blue.center, 4));
    /* Same scene except for the clip. Read a refracted pixel outside it. */
    for (int i = 0; i < 2; ++i) {
        clear_backdrop(0);
        glEnable(GL_SCISSOR_TEST);
        glScissor(i ? 0 : 136, i ? 0 : 96, i ? 320 : 48, i ? 240 : 48);
        clear_backdrop(1);
        glDisable(GL_SCISSOR_TEST);
        Frame frame = present_frame(display, surface, i ? "full-clear" : "scissor-clear", COMPLETE);
        assert(frame.quads == 1 && frame.runs == 1);
        if (i) assert(!memcmp(frame.left, blue.left, 4));
        else assert(frame.left[0] > frame.left[2] + 40);
    }
    /* The blur footprint extends beyond the dirty centre. A previous lens
     * is not a background, even if the corner marker was submitted. */
    glEnable(GL_SCISSOR_TEST);
    glScissor(136, 96, 48, 48);
    clear_backdrop(0);
    Frame isolated = present_frame(display, surface, "isolated-clip", COMPLETE);
    assert(!isolated.quads && !isolated.runs && !isolated.hits);
    glDisable(GL_SCISSOR_TEST);
    clear_backdrop(1);
    home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
    glEnable(GL_SCISSOR_TEST);
    glScissor(0, 0, 4, 4);
    Frame hidden = present_frame(display, surface, "fully-clipped-lens", LENS);
    assert(!hidden.quads && hidden.center[2] > blue.center[2] + 20);
    glDisable(GL_SCISSOR_TEST);

    for (int i = 0; i < 2; ++i) {
        clear_backdrop(0);
        if (!i) {
            glEnable(GL_SCISSOR_TEST);
            glScissor(136, 96, 48, 48);
        }
        home_quad(test_program, test_base, 0, 0, 0, 320, 240);
        glDisable(GL_SCISSOR_TEST);
        Frame frame = present_frame(display, surface, i ? "full-quad" : "scissor-quad", COMPLETE);
        assert(frame.quads && frame.runs == 1 && !frame.hits);
        if (i) assert(frame.left[0] < 60);
        else assert(frame.left[0] > 120);
    }

    /* No current-frame capture survives a change of draw surface or FBO. */
    EGLint size[] = {EGL_WIDTH, 320, EGL_HEIGHT, 240, EGL_NONE};
    EGLSurface other = eglCreatePbufferSurface(display, config, size);
    assert(other != EGL_NO_SURFACE);
    clear_backdrop(0);
    home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
    assert(tls_armedSlots == 8 && eglMakeCurrent(display, other, other, context));
    assert(!tls_armedSlots && !present_frame(display, other, "other-surface", LENS).quads);
    clear_backdrop(0);
    assert(present_frame(display, other, "other-red", COMPLETE).runs == 1);
    assert(eglMakeCurrent(display, surface, surface, context));
    assert(eglDestroySurface(display, other));
    clear_backdrop(0);
    assert(present_frame(display, surface, "surface-return", COMPLETE).runs == 1);
    GLuint src, fbo;
    SavedGLState saved;
    begin_internal_gl_pass(&saved);
    assert(make_fbo_tex(320,240,&src,&fbo));
    end_internal_gl_pass(&saved);
    clear_backdrop(0);
    home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
    assert(tls_armedSlots == 8);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, 0);
    assert(!tls_armedSlots && !present_frame(display, surface, "other-fbo", LENS).quads);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    clear_backdrop(1);
    Frame offscreen = present_frame(display, surface, "offscreen", COMPLETE);
    assert(offscreen.runs == 1 && !offscreen.quads && !memcmp(offscreen.center, blue.center, 4));
    glBindFramebuffer(GL_FRAMEBUFFER, 0);
    /* Both blits have identical arguments, but the source FBO changes. */
    if (g_gpu.isGles3) {
        for (int i = 0; i < 2; ++i) {
            glBindFramebuffer(GL_FRAMEBUFFER, fbo);
            clear_backdrop(i);
            glBindFramebuffer(GL_DRAW_FRAMEBUFFER, 0);
            glBlitFramebuffer(0,0,320,240,0,0,320,240,GL_COLOR_BUFFER_BIT,GL_NEAREST);
            glBindFramebuffer(GL_READ_FRAMEBUFFER, 0);
            Frame f = present_frame(display,surface,i ? "blit-blue" : "blit-red",COMPLETE);
            assert(f.runs == 1 && !f.hits && f.quads == 1);
            assert(!memcmp(f.center, i ? blue.center : red.center, 4));
        }
    }
    glDeleteFramebuffers(1,&fbo);
    glDeleteTextures(1,&src);
    clear_backdrop(1);
    home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
    home_quad(test_program, test_base, test_diffuse, 60, 40, 200, 160);
    assert(g_stats.glassDrawsCurFrame == 1);
    clear_backdrop(0);
    Frame wiped = present_frame(display,surface,"overwritten-glass",0);
    assert(!wiped.quads && wiped.center[0] > red.center[0] + 20);
    /* A failed attempt must not supply the next frame's cache hit. */
    clear_backdrop(0);
    home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
    home_quad(test_program, test_base, test_diffuse, 60, 40, 200, 160);
    PFN_eglSwapBuffers swap = real_eglSwapBuffers;
    uint64_t before = g_stats.totalSwaps;
    real_eglSwapBuffers = fail_swap;
    assert(!eglSwapBuffers(display, surface));
    real_eglSwapBuffers = swap;
    assert(!tls_armedSlots && g_stats.totalSwaps == before);
    clear_backdrop(0);
    Frame retry = present_frame(display, surface, "retry-red", COMPLETE);
    assert(retry.runs == 1 && !retry.hits && !memcmp(retry.center, red.center, 4));

    /* Only a lower glass control moves. The modal backdrop must see it. */
    for (int i = 0; i < 3; ++i) {
        clear_backdrop(0);
        barrier.slot = 4;
        glass.slot = 0;
        register_tag(test_barrier, &barrier);
        register_tag(test_diffuse, &glass);
        home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
        home_quad(test_program, test_base, test_diffuse, i ? 120 : 60, 40, 140, 160);
        assert(g_stats.drawnSlots == 1);
        barrier.slot = 7;
        glass.slot = 3;
        register_tag(test_barrier, &barrier);
        register_tag(test_diffuse, &glass);
        uint64_t runs = g_gpu.slots[3].runs, hits = g_gpu.slots[3].hits;
        home_quad(test_program, test_barrier, 0, 0, 0, 1, 1);
        assert(g_gpu.slots[3].runs == runs + (i < 2) && g_gpu.slots[3].hits == hits + (i == 2));
        assert(eglSwapBuffers(display, surface));
    }
}

static void test_hero_extent(EGLDisplay display, EGLSurface surface, GLuint program, GLuint art,
                             GLuint nav, GLuint pill, unsigned char *image) {
    enum { bytes = 1920 * 900 * 4 };
    unsigned char *reference = malloc(bytes), *actual = malloc(bytes);
    assert(reference && actual);
    /* The real non-default framebuffer takes the complete capture path.
     * Compare its pixels to the same scene on the packed display target. */
    GLuint refTex, refFbo;
    SavedGLState saved;
    begin_internal_gl_pass(&saved);
    assert(make_fbo_tex(1920, 1080, &refTex, &refFbo));
    end_internal_gl_pass(&saved);
    unsigned fullKib = 0, priorCenter = 0;
    const unsigned center = (32 * 1920 + 960) * 4;
    for (int pass = 0; pass < 3; ++pass) {
        glBindFramebuffer(GL_FRAMEBUFFER, pass ? 0 : refFbo);
        test_now += 600000000;
        glBindTexture(GL_TEXTURE_2D, art);
        if (pass == 2) {
            /* Only update the area behind the lowered dots, in the same texture. */
            for (int y = 560; y < 600; ++y)
                for (int x = 540; x < 740; ++x)
                    image[(1280*y + x)*4] ^= 255;
        }
        glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, 1280, 720, GL_RGBA, GL_UNSIGNED_BYTE, image);
        home_quad(program, art, 0, 0, 0, 1920, 1080);
        home_quad(program, test_barrier, 0, 0, 0, 1, 1);
        home_quad(program, nav, 0, 0, 0, 1, 1);
        assert(tls_navFromHero);
        GlassSlot *slot = &g_gpu.slots[0];
        assert(slot->allocH == (pass ? 752 : 952));
        if (!pass) fullKib = slot_vram_kib(slot);
        home_quad(program, test_base, pill, 80, 54, 1416, 76);
        home_quad(program, test_base, pill, 1684, 64, 156, 52);
        home_quad(program, test_base, test_diffuse, 328, 455, 230, 72);
        home_quad(program, test_base, test_diffuse, 413, 706, 66, 66);
        home_quad(program, test_base, test_diffuse, 857, 687, 206, 28);
        tls_hasMatrix = 1;
        tls_model[13] = 166.0f;
        home_quad(program, test_base, test_diffuse, 857, 687, 206, 28);
        tls_model[13] = 0.0f;
        tls_hasMatrix = 0;
        assert(g_stats.drawnSlots == (pass ? 3u : 0u) && g_stats.glassDrawsCurFrame == (pass ? 6 : 0));
        assert(slot->boundsFallbacks == 0);
        unsigned char *target = pass ? actual : reference;
        glReadPixels(0, 180, 1920, 900, GL_RGBA, GL_UNSIGNED_BYTE, target);
        assert(glGetError() == GL_NO_ERROR);
        if (pass == 1) {
            unsigned delta = 0, changed = 0;
            for (int i = 0; i < bytes; ++i) {
                unsigned d = abs((int)reference[i] - actual[i]);
                if (d > delta) delta = d;
                changed += d != 0;
                if ((i & 3) == 3) assert(reference[i] == actual[i]);
            }
            printf("{\"phase\":\"hero-extent\",\"full_kib\":%u,\"bands_kib\":%u,"
                   "\"changed_channels\":%u,\"max_delta\":%u}\n",
                   fullKib, slot_vram_kib(slot), changed, delta);
            fflush(stdout);
            assert(delta <= 2 && slot_vram_kib(slot) < fullKib);
            priorCenter = actual[center];
        } else if (pass == 2) {
            /* Read the refracted centre, not the uncovered background. */
            assert(abs((int)actual[center] - (int)priorCenter) >= 5);
            test_unsupported_poses(program, pill);
        }
        glBindFramebuffer(GL_FRAMEBUFFER, 0);
        assert(eglSwapBuffers(display, surface));
    }
    glDeleteFramebuffers(1, &refFbo);
    glDeleteTextures(1, &refTex);
    snapshot_stats("bands");
    /* A still directory retains its own slot 1 while detail navigates on
     * top. The shared reference must not evict the parent on every frame. */
    for (int i = 0; i < 4; ++i) {
        GlassSlot *parent = &g_gpu.slots[1];
        uint64_t runs = g_stats.blurRuns, hits = parent->hits, shared = parent->shared;
        glActiveTexture(GL_TEXTURE1);
        glBindTexture(GL_TEXTURE_2D, 0);
        home_quad(program, art, 0, 0, 0, 1920, 1080);
        home_quad(program, nav, 0, 0, 0, 1, 1);
        assert(!tls_navFromHero);
        home_quad(program, test_base, pill, 102, 60, 164, 60);
        home_quad(program, art, 0, 0, 0, 1920, 1080);
        home_quad(program, test_barrier, 0, 0, 0, 1, 1);
        home_quad(program, nav, 0, 0, 0, 1, 1);
        assert(tls_navFromHero && parent->shared == shared + 1);
        home_quad(program, test_base, pill, 1684, 64, 156, 52);
        if (i) assert(g_stats.blurRuns == runs && parent->hits == hits + 1);
        test_now += 16666667;
        assert(eglSwapBuffers(display, surface));
    }
    glViewport(0, 0, 1280, 720);
    home_quad(program, art, 0, 0, 0, 1280, 720);
    home_quad(program, test_barrier, 0, 0, 0, 1, 1);
    assert(g_gpu.slots[0].allocH == g_gpu.slots[0].roiH);
    assert(!g_gpu.slots[0].fused && g_gpu.slots[0].texQtrTmp);
    assert(eglSwapBuffers(display, surface));
    free(reference);
    free(actual);
}

static void test_marker_boundaries(EGLDisplay display, EGLConfig config, EGLContext context,
                                   EGLSurface surface, GLuint program, GLuint nav) {
    const EGLint size[] = {EGL_WIDTH, 1920, EGL_HEIGHT, 1080, EGL_NONE};
    EGLSurface other = eglCreatePbufferSurface(display, config, size);
    assert(other != EGL_NO_SURFACE);
    GLuint vbo;
    glGenBuffers(1, &vbo);
    assert(vbo);
    const float verts[][2] = {{20,20}, {320,20}, {20,180}, {320,180}};
    const unsigned short indices[] = {0,1,2,2,1,3};
    enum { ARRAYS, ELEMENTS, FBO, VIEWPORT, FAILED, SURFACE, PLAYER, N_CASES };
    for (int kind = 0; kind < N_CASES; ++kind) {
        BobbiTag barrier = {.kind = TAG_BARRIER, .slot = 4, .shapeOrRoi = kind == PLAYER ? 0 : 2};
        register_tag(test_barrier, &barrier);
        uint64_t shared = g_gpu.slots[1].shared;
        glClearColor(.2f, .3f, .4f, 1.f);
        glClear(GL_COLOR_BUFFER_BIT);
        home_quad(program, test_barrier, 0, 0, 0, 1, 1);
        assert(!!tls_afterHero == (kind != PLAYER));
        if (kind == PLAYER)
            assert(!g_gpu.slots[0].fused && g_gpu.slots[0].texEighth);
        if (kind == ARRAYS || kind == ELEMENTS) {
            glBindTexture(GL_TEXTURE_2D, test_base);
            glUseProgram(program);
            glBindBuffer(GL_ARRAY_BUFFER, vbo);
            glBufferData(GL_ARRAY_BUFFER, sizeof(verts), verts, GL_STATIC_DRAW);
            glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, NULL);
            glEnableVertexAttribArray(0);
            if (kind == ARRAYS) glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
            else glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, indices);
            glDisableVertexAttribArray(0);
            glBindBuffer(GL_ARRAY_BUFFER, 0);
            glUseProgram(0);
        } else if (kind == FBO) {
            glBindFramebuffer(GL_FRAMEBUFFER, 0);
        } else if (kind == VIEWPORT) {
            glViewport(0, 0, 1920, 1080);
        } else if (kind == FAILED) {
            PFN_eglSwapBuffers swap = real_eglSwapBuffers;
            real_eglSwapBuffers = fail_swap;
            assert(!eglSwapBuffers(display, surface));
            real_eglSwapBuffers = swap;
            mode_file(0); /* The failed attempt must not mask a mode change. */
        } else if (kind == SURFACE) {
            assert(eglMakeCurrent(display, other, other, context));
        }
        home_quad(program, nav, 0, 0, 0, 1, 1);
        assert(!tls_navFromHero && g_gpu.slots[1].shared == shared);
        if (kind == FAILED) {
            assert(!g_runtimeEnabled && !tls_armedSlots);
            mode_file(1);
        }
        assert(glGetError() == GL_NO_ERROR);
        if (kind == SURFACE) assert(eglMakeCurrent(display, surface, surface, context));
        test_now += 16666667;
        assert(eglSwapBuffers(display, surface));
    }
    glDeleteBuffers(1, &vbo);
    assert(eglDestroySurface(display, other));
}

static PFN_glBindFramebuffer original_bind;
static unsigned lens_binds;

static void count_framebuffer_binds(GLenum target, GLuint fbo) {
    ++lens_binds;
    original_bind(target, fbo);
}

static void test_texture_epochs(void) {
    /* Two IDs in one probe chain, then in-place upload and ID recycling. */
    GLuint base = 37, diffuse = base + EPOCH_BUCKETS;
    uint32_t a, b, priorA, priorB;
    draw_tex_epochs(0, 0, &a, &b);
    assert(!a && !b);
    bump_tex_epoch(base);
    bump_tex_epoch(diffuse);
    draw_tex_epochs(base, diffuse, &priorA, &priorB);
    assert(priorA && priorB && priorA != priorB);
    bump_tex_epoch(base);
    draw_tex_epochs(base, base, &a, &b);
    assert(a > priorA && a == b);
    drop_tex_epoch(base);
    draw_tex_epochs(base, diffuse, &a, &b);
    assert(!a && b == priorB);
    /* Updating the second colliding ID must not leave its old epoch
     * behind the hole created by deleting the first. */
    bump_tex_epoch(diffuse);
    draw_tex_epochs(0, diffuse, &a, &b);
    assert(!a && b > priorB);
    drop_tex_epoch(diffuse);
    draw_tex_epochs(base, diffuse, &a, &b);
    assert(!a && !b);
    bump_tex_epoch(base);
    draw_tex_epochs(base, 0, &a, &b);
    assert(a > priorB && !b);
    drop_tex_epoch(base);
}

static void test_lens_state(EGLDisplay display, EGLSurface surface, GLuint program, GLuint art,
                            GLuint nav, GLuint pill) {
    home_quad(program, art, 0, 0, 0, 1920, 1080);
    home_quad(program, test_barrier, 0, 0, 0, 1, 1);
    home_quad(program, nav, 0, 0, 0, 1, 1);
    assert(tls_navFromHero);
    GLuint read = 0, vbo;
    if (g_gpu.isGles3) {
        glGenFramebuffers(1, &read);
        glBindFramebuffer(GL_READ_FRAMEBUFFER, read);
    }
    glGenBuffers(1, &vbo);
    glBindBuffer(GL_ARRAY_BUFFER, vbo);
    glBufferData(GL_ARRAY_BUFFER, 128, NULL, GL_STATIC_DRAW);
    glVertexAttribPointer(2, 2, GL_FLOAT, GL_FALSE, 16, (const void *)8);
    glEnableVertexAttribArray(2);
    glBindBuffer(GL_ARRAY_BUFFER, 0);
    glEnable(GL_DEPTH_TEST);
    glEnable(GL_SCISSOR_TEST);
    glScissor(91, 900, 180, 171);
    glDisable(GL_BLEND);
    glBlendFuncSeparate(GL_ONE, GL_ZERO, GL_ZERO, GL_ONE);
    original_bind = real_glBindFramebuffer;
    real_glBindFramebuffer = count_framebuffer_binds;
    home_quad(program, test_base, pill, 102, 60, 164, 60);
    real_glBindFramebuffer = original_bind;
    assert(g_stats.glassDrawsCurFrame == 1 && !lens_binds);
    GLint value, rect[4];
    glGetIntegerv(GL_FRAMEBUFFER_BINDING, &value);
    assert(value == 0);
    if (read) {
        glGetIntegerv(0x8CAA /* GL_READ_FRAMEBUFFER_BINDING */, &value);
        assert((GLuint)value == read);
        glBindFramebuffer(GL_READ_FRAMEBUFFER, 0);
        glDeleteFramebuffers(1, &read);
    }
    glGetIntegerv(GL_VIEWPORT, rect);
    assert(!rect[0] && !rect[1] && rect[2] == 1920 && rect[3] == 1080);
    glGetIntegerv(GL_SCISSOR_BOX, rect);
    assert(rect[0] == 91 && rect[1] == 900 && rect[2] == 180 && rect[3] == 171);
    assert(glIsEnabled(GL_SCISSOR_TEST) && glIsEnabled(GL_DEPTH_TEST) && !glIsEnabled(GL_BLEND));
    glGetIntegerv(GL_BLEND_SRC_RGB, &value);
    assert(value == GL_ONE);
    glGetIntegerv(GL_BLEND_SRC_ALPHA, &value);
    assert(value == GL_ZERO);
    glGetVertexAttribiv(2, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &value);
    assert(value);
    glGetVertexAttribiv(2, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &value);
    assert((GLuint)value == vbo);
    void *offset;
    glGetVertexAttribPointerv(2, GL_VERTEX_ATTRIB_ARRAY_POINTER, &offset);
    assert(offset == (void *)8 && glGetError() == GL_NO_ERROR);
    glDisableVertexAttribArray(2);
    glDeleteBuffers(1, &vbo);
    glDisable(GL_DEPTH_TEST);
    glDisable(GL_SCISSOR_TEST);
    test_now += 16666667;
    assert(eglSwapBuffers(display, surface));
}

static GLint no_frost_texel(GLuint program, const GLchar *name) {
    return strcmp(name, "u_frostTexel") == 0 ? -1 : original_uniform(program, name);
}

static void test_filter_fallback(EGLDisplay display, EGLSurface surface, EGLConfig config,
                                 EGLContext context, GLuint program, GLuint art, GLuint nav, GLuint pill) {
    /* Simulate a driver without the fused shading interface. It must
     * render the same scene with the regular filter, then recover in
     * the next working context. All three draws share the input texture. */
    EGLint version[] = {EGL_CONTEXT_CLIENT_VERSION, g_gpu.isGles3 ? 3 : 2, EGL_NONE};
    EGLContext other = eglCreateContext(display, config, context, version);
    assert(other != EGL_NO_CONTEXT);
    BobbiTag hero = {.kind = TAG_BARRIER, .slot = 4, .shapeOrRoi = 2};
    register_tag(test_barrier, &hero);
    enum { bytes = 1920 * 150 * 4 };
    unsigned char *ref = malloc(bytes), *pixels = malloc(bytes);
    assert(ref && pixels);
    original_uniform = real_glGetUniformLocation;
    for (int pass = 0; pass < 3; ++pass) {
        assert(eglMakeCurrent(display, surface, surface, pass == 1 ? other : context));
        real_glGetUniformLocation = pass == 1 ? no_frost_texel : original_uniform;
        glViewport(0, 0, 1920, 1080);
        home_quad(program, art, 0, 0, 0, 1920, 1080);
        home_quad(program, test_barrier, 0, 0, 0, 1, 1);
        home_quad(program, nav, 0, 0, 0, 1, 1);
        home_quad(program, test_base, pill, 102, 60, 164, 60);
        const GlassSlot *slot = &g_gpu.slots[0];
        assert(slot->fused == (pass != 1) && !!g_gpu.progFused == slot->fused);
        GLint unit;
        glGetUniformiv(g_gpu.progGlass, real_glGetUniformLocation(g_gpu.progGlass, "u_texSharp"), &unit);
        assert(unit == 0);
        glGetUniformiv(g_gpu.progGlass, real_glGetUniformLocation(g_gpu.progGlass, "u_texBlur"), &unit);
        assert(unit == 1);
        assert(!!slot->texQtrTmp == !slot->fused && !!slot->texEighth == !slot->fused);
        assert(tls_navFromHero && g_stats.drawnSlots == 2 && g_stats.glassDrawsCurFrame == 1);
        glReadPixels(0, 930, 1920, 150, GL_RGBA, GL_UNSIGNED_BYTE, pass ? pixels : ref);
        assert(glGetError() == GL_NO_ERROR);
        if (pass) {
            unsigned peak = 0;
            for (int i = 0; i < bytes; ++i) {
                unsigned d = abs((int)ref[i] - pixels[i]);
                if (d > peak) peak = d;
                if (i % 4 == 3) assert(!d);
            }
            printf("{\"phase\":\"filter-recovery\",\"fused\":%d,\"max_delta\":%u}\n",
                   slot->fused, peak);
            fflush(stdout);
            assert(peak <= (pass == 1 ? 8u : 0u));
        }
        test_now += 16666667;
        assert(eglSwapBuffers(display, surface));
    }
    assert(eglDestroyContext(display, other));
    free(ref);
    free(pixels);
}

/* Kodi's GUIFontTTFGLES submits glyphs with a VBO, index buffer and zero
 * index offset. The hook cannot infer their pixels from the buffer names.
 * Draw outside both capture regions, as a label below the directory tabs
 * or to the right of the expanded Home sidebar would be. */
static void test_navigation_backdrop(EGLDisplay display, EGLSurface surface, GLuint program,
                                     GLuint art, GLuint nav, GLuint pill) {
    const float vertices[][2] = {{920,500}, {940,500}, {920,530}, {940,530}};
    const unsigned short indices[] = {0,1,2,1,3,2};
    GLuint buffers[2];
    glGenBuffers(2, buffers);
    glBindBuffer(GL_ARRAY_BUFFER, buffers[0]);
    glBufferData(GL_ARRAY_BUFFER, sizeof(vertices), vertices, GL_STATIC_DRAW);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, buffers[1]);
    glBufferData(GL_ELEMENT_ARRAY_BUFFER, sizeof(indices), indices, GL_STATIC_DRAW);
    glBindBuffer(GL_ARRAY_BUFFER, 0);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);
    GLuint side = make_rgba_tex(16, 4), panel = make_rgba_tex(16, 4);
    BobbiTag sidebar = {.kind = TAG_BARRIER, .slot = 10, .shapeOrRoi = 4};
    BobbiTag material = {.kind = TAG_GLASS, .slot = 2, .shapeOrRoi = 41, .bevelPx = 4,
                         .refractPx = 3, .rimClarity = 55, .tintAlpha = 105,
                         .specStrength = 108, .vibrancy = 135};
    register_tag(side, &sidebar);
    register_tag(panel, &material);
    for (int s = 1; s <= 2; ++s) {
        GlassSlot *slot = &g_gpu.slots[s];
        GLuint marker = s == 1 ? nav : side;
        unsigned char pixels[6][4];
        unsigned hitsByOrder[2] = {0};
        for (int frame = 0; frame < 6; ++frame) {
            uint64_t runs = slot->runs, hits = slot->hits;
            test_now += 16666667;
            clear_backdrop(frame >= 4);
            if (frame >= 2)
                home_quad(program, marker, 0, 0, 0, 1, 1);
            glBindTexture(GL_TEXTURE_2D, art);
            glUseProgram(program);
            glBindBuffer(GL_ARRAY_BUFFER, buffers[0]);
            glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, buffers[1]);
            glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, NULL);
            glEnableVertexAttribArray(0);
            glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, NULL);
            glDisableVertexAttribArray(0);
            glBindBuffer(GL_ARRAY_BUFFER, 0);
            glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);
            glUseProgram(0);
            assert(tls_scene[s == 1 ? 1 : 4].untracked);
            if (frame < 2)
                home_quad(program, marker, 0, 0, 0, 1, 1);
            if (s == 1)
                home_quad(program, test_base, pill, 102, 60, 164, 60);
            else
                home_quad(program, test_base, panel, 35, 35, 340, 1010);
            glReadPixels(184, 990, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, pixels[frame]);
            assert(glGetError() == GL_NO_ERROR);
            assert(eglSwapBuffers(display, surface) && g_stats.presentedSlots == (1u << s));
            int hit = frame == 3 || frame == 5;
            assert(slot->hits == hits + hit && slot->runs == runs + !hit);
            hitsByOrder[frame >= 2] += slot->hits - hits;
            if (frame == 1) assert(!strcmp(slot->lastReason, "unverified_scene"));
            assert(slot->reusable == (frame >= 2));
        }
        for (int f = 1; f < 4; ++f) assert(!memcmp(pixels[0], pixels[f], 4));
        assert(memcmp(pixels[3], pixels[4], 4) && !memcmp(pixels[4], pixels[5], 4));
        printf("{\"phase\":\"navigation-backdrop\",\"slot\":%d,\"foreground_first_hits\":%u,"
               "\"backdrop_first_hits\":%u,\"changed_background_refreshed\":true}\n",
               s, hitsByOrder[0], hitsByOrder[1]);
    }
    glDeleteBuffers(2, buffers);
    glDeleteTextures(1, &panel);
    glDeleteTextures(1, &side);
}

static void test_adjacent_nav(EGLDisplay display, EGLConfig config, EGLContext context) {
    EGLint size[] = {EGL_WIDTH, 1920, EGL_HEIGHT, 1080, EGL_NONE};
    EGLSurface surface = eglCreatePbufferSurface(display, config, size);
    assert(surface != EGL_NO_SURFACE && eglMakeCurrent(display, surface, surface, context));
    glViewport(0, 0, 1920, 1080);
    GLuint program = link_program_2attr(
        "#version 100\nattribute vec2 m_attrpos; varying vec2 uv; void main(){"
        "uv=m_attrpos/vec2(1920.,1080.); gl_Position=vec4(uv.x*2.-1.,1.-2.*uv.y,0.,1.);}",
        "#version 100\nprecision mediump float; varying vec2 uv; uniform sampler2D art;"
        "void main(){gl_FragColor=texture2D(art,uv);}", "m_attrpos", "a_uv");
    assert(program && glGetAttribLocation(program, "m_attrpos") == 0);
    GLuint art = make_rgba_tex(1280, 720);
    GLuint nav = make_rgba_tex(16, 4), pill = make_rgba_tex(16, 4);
    BobbiTag hero = {.kind = TAG_BARRIER, .slot = 4, .shapeOrRoi = 2};
    BobbiTag top = {.kind = TAG_BARRIER, .slot = 5, .shapeOrRoi = 1};
    BobbiTag material = {.kind = TAG_GLASS, .slot = 1, .bevelPx = 5, .refractPx = 4,
                         .rimClarity = 94, .tintAlpha = 116, .specStrength = 96, .vibrancy = 140};
    register_tag(test_barrier, &hero);
    register_tag(nav, &top);
    register_tag(pill, &material);
    material.slot = 0;
    material.tintAlpha = 118;
    material.rimClarity = 92;
    material.specStrength = 115;
    material.vibrancy = 135;
    register_tag(test_diffuse, &material);
    enum { artBytes = 1280 * 720 * 4, bandBytes = 1920 * 150 * 4 };
    unsigned char *image = malloc(artBytes), *reference = malloc(bandBytes), *actual = malloc(bandBytes);
    assert(image && reference && actual);
    const char *file = getenv("BOBBI_TEST_ART_RGBA");
    if (file) {
        FILE *input = fopen(file, "rb");
        assert(input && fread(image, 1, artBytes, input) == artBytes);
        fclose(input);
    } else {
        for (int i = 0; i < artBytes/4; ++i) {
            int x = i % 1280, y = i / 1280;
            image[i*4] = ((x/11 + y/13) & 1) ? 255 : 13;
            image[i*4+1] = (x + 5*y) & 255;
            image[i*4+2] = (7*x + 3*y) & 255;
            image[i*4+3] = 255;
        }
    }
    GlassSlot *slot0 = &g_gpu.slots[0], *slot1 = &g_gpu.slots[1];
    for (int pass = 0; pass < 6; ++pass) {
        /* The reference and shared passes see the same pixels. Replacing
         * one texture in place tests the last change with no settling draw. */
        test_now += 600000000;
        glBindTexture(GL_TEXTURE_2D, art);
        if (pass == 5)
            for (int i = 0; i < artBytes; i += 4) image[i] ^= 255;
        if (pass != 2)
            glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, 1280, 720, GL_RGBA, GL_UNSIGNED_BYTE, image);
        uint64_t runs = slot1->runs, hits = slot1->hits, shared = slot1->shared;
        uint64_t heroRuns = slot0->runs;
        home_quad(program, art, 0, 0, 0, 1920, 1080);
        home_quad(program, test_barrier, 0, 0, 0, 1, 1);
        if (pass == 0)
            glViewport(0, 0, 1920, 1080); /* Break adjacency without changing pixels. */
        if (pass == 3)
            home_quad(program, art, 0, 0, 0, 300, 160);
        if (pass == 4) {
            glClearColor(1, 0, 0, 1);
            glClear(GL_COLOR_BUFFER_BIT);
            assert(!tls_armedSlots);
        }
        home_quad(program, nav, 0, 0, 0, 1, 1);
        int reuse = pass == 1 || pass == 2 || pass == 5;
        assert(tls_navFromHero == reuse);
        assert(slot0->fused && slot1->fused);
        assert(slot0->texHalf[0] && slot0->texHalf[1] && slot0->texBlur[0] && slot0->texBlur[1]);
        assert(!slot1->texQtrTmp && !slot1->texEighth);
        assert(slot0->runs == heroRuns + (pass != 2));
        assert(slot1->runs == runs + !reuse && slot1->hits == hits && slot1->shared == shared + reuse);
        if (pass == 2) {
            glEnable(GL_SCISSOR_TEST);
            glScissor(0, 0, 1920, 24); /* Below both sampled regions. */
            clear_backdrop(0);
            glDisable(GL_SCISSOR_TEST);
            assert(tls_armedSlots == 3 && tls_navFromHero);
        }
        home_quad(program, test_base, test_diffuse, 324, 574, 66, 66);
        home_quad(program, test_base, pill, 102, 60, 164, 60);
        home_quad(program, test_base, pill, 1684, 64, 156, 52);
        /* The clear erased Hero. The new Nav marker cannot stand in for it. */
        unsigned expected = pass == 4 ? 2 : 3;
        assert(g_stats.drawnSlots == expected && g_stats.glassDrawsCurFrame == (int)expected);
        glReadPixels(0, 930, 1920, 150, GL_RGBA, GL_UNSIGNED_BYTE, actual);
        assert(glGetError() == GL_NO_ERROR);
        if (pass == 0) {
            memcpy(reference, actual, bandBytes);
        } else if (pass <= 2) {
            unsigned peak = 0, changed = 0;
            for (int i = 0; i < bandBytes; ++i) {
                unsigned delta = abs((int)actual[i] - reference[i]);
                if (delta > peak) peak = delta;
                changed += delta != 0;
            }
            printf("{\"phase\":\"nav-pixels\",\"cached\":%d,\"changed_channels\":%u,"
                   "\"max_delta\":%u}\n", pass == 2, changed, peak);
            fflush(stdout);
            assert(peak <= 2);
        } else if (pass == 4 || pass == 5) {
            assert(memcmp(actual, reference, bandBytes) != 0);
        }
        assert(eglSwapBuffers(display, surface));
        assert(!tls_navFromHero && !tls_afterHero && g_stats.presentedSlots == expected);
    }
    snapshot_stats("shared");
    test_lens_state(display, surface, program, art, nav, pill);
    test_hero_extent(display, surface, program, art, nav, pill, image);
    glViewport(0, 0, 1920, 1080);
    test_navigation_backdrop(display, surface, program, art, nav, pill);
    test_marker_boundaries(display, config, context, surface, program, nav);
    test_filter_fallback(display, surface, config, context, program, art, nav, pill);
    free(actual);
    free(reference);
    free(image);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    test_texture_epochs();
    test_runtime = argv[1];
    PFNEGLGETPLATFORMDISPLAYEXTPROC get_display =
        (PFNEGLGETPLATFORMDISPLAYEXTPROC)eglGetProcAddress("eglGetPlatformDisplayEXT");
    assert(get_display);
    EGLDisplay display = get_display(EGL_PLATFORM_SURFACELESS_MESA, EGL_DEFAULT_DISPLAY, NULL);
    assert(display != EGL_NO_DISPLAY && eglInitialize(display, NULL, NULL));
    assert(eglBindAPI(EGL_OPENGL_ES_API));
    EGLint attr[] = {EGL_SURFACE_TYPE, EGL_PBUFFER_BIT, EGL_RENDERABLE_TYPE, EGL_OPENGL_ES2_BIT,
        EGL_RED_SIZE, 8, EGL_GREEN_SIZE, 8, EGL_BLUE_SIZE, 8, EGL_ALPHA_SIZE, 8, EGL_NONE};
    EGLConfig config;
    EGLint count;
    assert(eglChooseConfig(display, attr, &config, 1, &count) && count == 1);
    EGLint size[] = {EGL_WIDTH, 320, EGL_HEIGHT, 240, EGL_NONE};
    EGLSurface surface = eglCreatePbufferSurface(display, config, size);
    const int requested = getenv("TEST_ES3") ? 3 : 2;
    EGLint version[] = {EGL_CONTEXT_CLIENT_VERSION, requested, EGL_NONE};
    EGLContext context = eglCreateContext(display, config, EGL_NO_CONTEXT, version);
    assert(surface != EGL_NO_SURFACE && context != EGL_NO_CONTEXT);
    assert(eglMakeCurrent(display, surface, surface, context));
    ensure_symbols();
    g_hookActive = tls_isMainThread = 1;
    FILE *trace = start_swap_trace("1");
    test_program = link_program_2attr(
        "#version 100\nattribute vec2 a_pos; void main() {"
        "gl_Position = vec4(a_pos.x/159.5-1.0, 1.0-a_pos.y/119.5, 0.0, 1.0);}",
        "#version 100\nprecision mediump float; void main(){gl_FragColor=vec4(.12,.14,.16,1.0);}",
        "a_pos", "a_uv");
    assert(test_program);
    test_bg_program = background_program(
        "#version 100\nprecision mediump float; uniform vec4 m_unicol; void main(){gl_FragColor=m_unicol;}");
    assert(test_bg_program);
    assert(glGetAttribLocation(test_bg_program, "m_attrpos") == 0);
    test_bg_unicol_loc = glGetUniformLocation(test_bg_program, "m_unicol");
    assert(test_bg_unicol_loc >= 0);
    original_uniform = real_glGetUniformLocation;
    real_glGetUniformLocation = count_unicol;
    test_base = make_rgba_tex(16, 4);
    test_barrier = make_rgba_tex(16, 4);
    test_diffuse = make_rgba_tex(16, 4);
    BobbiTag barrier = {.kind = TAG_BARRIER, .slot = 7};
    BobbiTag glass = {.kind = TAG_GLASS, .slot = 3, .shapeOrRoi = 24,
        .bevelPx = 6, .refractPx = 5, .rimClarity = 80, .tintAlpha = 70,
        .specStrength = 50, .vibrancy = 70};
    register_tag(test_barrier, &barrier);
    register_tag(test_diffuse, &glass);
    glViewport(0, 0, 320, 240);
    glDisable(GL_BLEND);
    mode_file(1);
    assert(draw_frame(display, surface, "initial") == 1);
    assert(!g_gpu.slots[3].fused && g_gpu.slots[3].texEighth);
    test_now += 1000000000ULL;
    assert(draw_frame(display, surface, "initial-confirm") == 1);
    mode_file(0);
    test_now += 1000000000ULL;
    draw_frame(display, surface, "disable-edge");
    test_now += 1000000000ULL;
    assert(draw_frame(display, surface, "disabled") == 0);
    mode_file(1);
    test_now += 100000000ULL; /* first dirty frame falls inside the 2 Hz telemetry interval */
    int resumed = draw_frame(display, surface, "first-resume-frame");
    if (!resumed) return 3;

    /* R-GL-01 regression: pure m_unicol RGB changes must invalidate the scene
     * cache and update blurred glass output, while identical redraws still hit. */
    unsigned char red_center[4], red_repeat[4], blue_center[4], blue_repeat[4], blue_subtle[4];
    uint64_t runs_before, hits_before;

    test_now += 1000000000ULL;
    runs_before = g_stats.blurRuns;
    hits_before = g_stats.blurCacheHits;
    assert(draw_tinted_frame(display, surface, "rgb-red", 0.90f, 0.12f, 0.10f, 1.0f, red_center) == 1);
    assert(g_stats.blurRuns == runs_before + 1);
    assert(g_stats.blurCacheHits == hits_before);
    assert(red_center[0] > red_center[2] + 30);

    /* Identical scene redraw must hit cache without re-running Kawase blur. */
    test_now += 1000000000ULL;
    runs_before = g_stats.blurRuns;
    hits_before = g_stats.blurCacheHits;
    assert(draw_tinted_frame(display, surface, "rgb-red-repeat", 0.90f, 0.12f, 0.10f, 1.0f, red_repeat) == 1);
    assert(g_stats.blurRuns == runs_before);
    assert(g_stats.blurCacheHits == hits_before + 1);
    assert(memcmp(red_repeat, red_center, sizeof(red_center)) == 0);

    /* Pure RGB change (red -> blue, same geometry/texture/program/alpha) must
     * invalidate cache and refresh the refracted glass output pixels. */
    test_now += 1000000000ULL;
    runs_before = g_stats.blurRuns;
    hits_before = g_stats.blurCacheHits;
    assert(draw_tinted_frame(display, surface, "rgb-blue", 0.10f, 0.18f, 0.92f, 1.0f, blue_center) == 1);
    assert(g_stats.blurRuns == runs_before + 1);
    assert(g_stats.blurCacheHits == hits_before);
    assert(strcmp(g_gpu.slots[3].lastReason, "scene_geom") == 0);
    assert(memcmp(blue_center, red_center, sizeof(blue_center)) != 0);
    assert(blue_center[2] > blue_center[0] + 30);

    /* Identical redraw on the blue scene must hit cache again. */
    test_now += 1000000000ULL;
    runs_before = g_stats.blurRuns;
    hits_before = g_stats.blurCacheHits;
    assert(draw_tinted_frame(display, surface, "rgb-blue-repeat", 0.10f, 0.18f, 0.92f, 1.0f, blue_repeat) == 1);
    assert(g_stats.blurRuns == runs_before);
    assert(g_stats.blurCacheHits == hits_before + 1);
    assert(memcmp(blue_repeat, blue_center, sizeof(blue_center)) == 0);

    /* Subtle RGB change within the same coarse *4 bucket (0.92 vs 0.88) must
     * still invalidate under proper color quantization precision. */
    test_now += 1000000000ULL;
    runs_before = g_stats.blurRuns;
    hits_before = g_stats.blurCacheHits;
    assert(draw_tinted_frame(display, surface, "rgb-blue-subtle", 0.10f, 0.18f, 0.88f, 1.0f, blue_subtle) == 1);
    assert(g_stats.blurRuns == runs_before + 1);
    assert(g_stats.blurCacheHits == hits_before);
    assert(strcmp(g_gpu.slots[3].lastReason, "scene_geom") == 0);
    /* A five-frame color ramp with no sixth frame. An identical texture ID
     * does not authorize skipping the final dirty capture on smart redraw. */
    assert(g_gpu.isGles3 == (requested == 3));
    assert(g_gpu.blitSupported == (requested == 3));
    assert((g_gpu.slots[3].texSharp != 0) == (requested == 2));
    unsigned char ramp[4] = {0};
    for (int i = 0; i < 5; ++i) {
        test_now += 16666667ULL;
        int old_buffer = g_gpu.slots[3].activeBuf;
        char phase[32];
        snprintf(phase, sizeof(phase), "fast-%d", i);
        runs_before = g_stats.blurRuns;
        assert(draw_tinted_frame(display, surface, phase, .1f + .2f*i, .11f, .92f - .2f*i, 1.f, ramp));
        assert(g_stats.blurRuns == runs_before + 1);
        assert(g_gpu.slots[3].activeBuf != old_buffer);
        assert(g_stats.presentedSlots == (1u << 3));
    }
    assert(ramp[0] > ramp[2] + 40);

    /* Simulate nine 60 Hz blend steps and one still frame. Every alpha
     * change, including the final one, must reach the sampled glass. */
    glEnable(GL_BLEND);
    glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE_MINUS_DST_ALPHA, GL_ONE);
    unsigned char previous[4] = {0};
    for (int step = 1; step <= 10; ++step) {
        unsigned char pixel[4];
        uint64_t runs = g_stats.blurRuns, hits = g_stats.blurCacheHits;
        test_now += 16666667;
        float alpha = step <= 9 ? step / 9.f : 1.f;
        assert(draw_tinted_frame(display, surface, "backdrop-fade", .9f, .1f, .1f, alpha, pixel));
        assert(g_stats.blurRuns == runs + (step <= 9));
        assert(g_stats.blurCacheHits == hits + (step == 10));
        if (step <= 9) assert(pixel[0] > previous[0]);
        else assert(!memcmp(previous, pixel, 4));
        memcpy(previous, pixel, 4);
    }
    glDisable(GL_BLEND);

    if (requested == 3) {
        glGenFramebuffers(1, &separate_read);
        assert(separate_read != 0);
        glBindFramebuffer(GL_READ_FRAMEBUFFER, separate_read);
        test_now += 16666667ULL;
        assert(draw_tinted_frame(display, surface, "split-read", .1f, .12f, .93f, 1.f, ramp));
        glBindFramebuffer(GL_READ_FRAMEBUFFER, separate_read);
        glDeleteFramebuffers(1, &separate_read);
        assert(tls_readFbo == 0);
        separate_read = 0;
        PFN_glBlitFramebuffer original_blit = real_glBlitFramebuffer;
        real_glBlitFramebuffer = reject_blit;
        g_gpu.blitVerifiedFbo = -1;
        test_now += 16666667ULL;
        assert(draw_tinted_frame(display, surface, "blit-rejected", .95f, .09f, .1f, 1.f, ramp));
        assert(!g_gpu.blitSupported && g_gpu.slots[3].texSharp);
        assert(ramp[0] > ramp[2] + 40);
        real_glBlitFramebuffer = original_blit;
    }

    /* A failed swap is not a fresh frame and must not confirm live glass. */
    PFN_eglSwapBuffers swap = real_eglSwapBuffers;
    uint64_t before = g_stats.totalSwaps;
    real_eglSwapBuffers = fail_swap;
    g_stats.glassDrawsCurFrame = 1;
    g_stats.drawnSlots = 8;
    test_now += 1000000000ULL;
    assert(eglSwapBuffers(display, EGL_NO_SURFACE) == EGL_FALSE);
    assert(g_stats.totalSwaps == before && g_stats.glassDrawsCurFrame == 0);
    real_eglSwapBuffers = swap;
    assert(g_stats.failedSwaps == 1);

    /* Do not call a 30 fps UI a 30 Hz display. Do not count native 24p
     * presentation as repeated missed refreshes on a real 24 Hz output. */
    test_mode = "1080p60hz";
    cadence_frame(display, surface, 16666667ULL);
    uint64_t missed = g_stats.missedVsyncFrames;
    for (int i = 0; i < 24; ++i)
        cadence_frame(display, surface, 33333333ULL);
    assert(g_stats.missedVsyncFrames == missed + 24);
    test_mode = "2160p24hz";
    cadence_frame(display, surface, 1100000000ULL);
    for (int i = 0; i < 24; ++i)
        cadence_frame(display, surface, 41666667ULL);
    assert(g_stats.missedVsyncFrames == missed + 24);
    uint64_t gaps = g_stats.longSwapGaps;
    cadence_frame(display, surface, 125000000ULL);
    assert(g_stats.longSwapGaps == gaps + 1);
    assert(g_stats.missedVsyncFrames == missed + 24);
    test_mode = "unknown";
    assert(display_interval_ms() == 0.0);

    /* A retained pointer isn't current after the array was disabled or a
     * frame was presented. A subsequent draw must explicitly provide it. */
    assert(!tls_submittedAttribs && !tls_drawAttribs);
    assert(slot_vram_kib(&g_gpu.slots[3]) > 0);
    unregister_tex(test_barrier);
    unregister_tex(test_diffuse);
    assert(tag_count() == 0);
    test_now += 1000000000ULL;
    assert(draw_frame(display, surface, "unloaded") == 0);
    for (int i = 0; i < MAX_SLOTS; ++i)
        assert(!g_gpu.slots[i].valid && slot_vram_kib(&g_gpu.slots[i]) == 0);
    register_tag(test_barrier, &barrier);
    register_tag(test_diffuse, &glass);
    test_now += 16666667ULL;
    assert(draw_frame(display, surface, "after-visit") == 1);
    assert(slot_vram_kib(&g_gpu.slots[3]) > 0 && glGetError() == GL_NO_ERROR);

    /* Attribute successful captures to their own slot, even if only one
     * frame is submitted. The ordinary 300-sample ring is not the trace. */
    for (int i = 0; i < 2; ++i) {
        barrier.slot = 4 + i;
        glass.slot = i;
        register_tag(test_barrier, &barrier);
        register_tag(test_diffuse, &glass);
        test_now += 600000000;
        test_step = i ? 4321 : 1234;
        assert(draw_frame(display, surface, i ? "nav" : "hero") == 1);
        assert(g_stats.presentedSlots == (1u << i));
        assert(g_gpu.slots[i].submitNs == test_step);
    }
    test_step = 0;
    test_mode = "1080p60hz";
    for (int i = 0; i < 1024; ++i) {
        test_now += i == 11 ? 125000000 : i == 22 ? 100000 : 16666667;
        assert(eglSwapBuffers(display, surface));
    }
    /* Keep the caller's program and textures, switch EGL context and reuse
     * the very same surface. Only the GPU caches should be reset. */
    assert(unicol_queries == 0);
    EGLContext next = eglCreateContext(display, config, context, version);
    assert(next != EGL_NO_CONTEXT && next != context);
    glColorMask(GL_FALSE, GL_TRUE, GL_FALSE, GL_TRUE);
    glEnable(GL_SCISSOR_TEST);
    glScissor(0, 0, 2, 2);
    glViewport(0, 0, 80, 60);
    assert(eglMakeCurrent(display, surface, surface, next));
    assert(!tls_partialMask && !tls_scissorOn && tls_vp[2] == 320 && tls_vp[3] == 240);
    test_now += 600000000;
    test_step = 4321;
    assert(draw_frame(display, surface, "new-context") == 1);
    assert(g_gpu.ctx == next && !g_gpu.slots[0].valid && g_gpu.slots[1].valid);
    assert(g_gpu.slots[0].runs == 1 && g_gpu.slots[0].submitNs == 1234);
    assert(g_gpu.slots[1].runs == 2 && g_gpu.slots[1].submitNs == 2 * 4321);
    verify_swap_trace(trace);
    /* A broken diagnostic sink must end the trace, never fail the swap
     * or resume later with an apparently continuous sequence. */
    unsigned complete = g_trace.rows;
    g_trace.fd = open("/dev/null", O_RDONLY | O_CLOEXEC);
    assert(g_trace.fd >= 0);
    for (int i = 0; i < 2; ++i) {
        test_now += 600000000;
        assert(eglSwapBuffers(display, surface));
        assert(g_trace.fd == -1 && g_trace.rows == complete);
    }
    snapshot_stats("trace-stopped");
    test_backdrop_identity(display, config, surface, next);
    test_adjacent_nav(display, config, next);
    printf("{\"gles\":%d,\"tail_pixel_verified\":true,\"failed_swap_excluded\":true,"
           "\"cadence_60_24_verified\":true,\"capture_path\":\"%s\"}\n", requested,
           requested == 3 ? "blit_and_rejected_blit_copy" : "es2_copy");
    return 0;
}
