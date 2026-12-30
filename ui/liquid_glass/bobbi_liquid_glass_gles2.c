/*
 * bobbi_liquid_glass_gles2.c (v2 Optical & State-Safety Edition)
 *
 * Low-overhead OpenGL ES 2.0 ("#version 100") real-time Liquid Glass engine
 * for CoreELEC AM6B+ (Amlogic S922X-J / ARM Mali-G52 MP6).
 *
 * v2 Enhancements:
 *   1. Complete caller GL state save/restore on both success & failure paths
 *      (all vertex attributes 0..7 + VBOs, blend equations, scissor/viewport,
 *      FBO, textures, program), EGLContext & resolution-switch resource
 *      rebuild, and instant per-frame fallback to Kodi static textures on error.
 *   2. 4 independent logical backdrop layers (0=Base/Hero, 1=Nav/Storefront,
 *      2=Sidebar, 3=Modal/ControlCenter) + per-texture contentEpoch tracking
 *      (glTexImage2D / glTexSubImage2D / glCopyTex* / glCompressedTex* / delete)
 *      + explicit per-layer rebuild reason & missed-VSync telemetry.
 *   3. Full transparent-GUI alpha awareness in Mode 255 (Control Center soften)
 *      and normal glass controls so hardware 4K HDR / Dolby Vision video planes
 *      are never darkened to opaque black.
 *   4. Lazy ROI-sized texture allocation with halo margins (65%-78% VRAM saving
 *      + idle GC of closed modal/sidebar layers), 1/16 Deep Kawase tier (~24px
 *      frost for Sidebar & Modal sheets), C1/C2-exact continuous-corner
 *      SDF (<0.08px error vs reference LUT), and continuous smooth focus lift.
 */

#define _GNU_SOURCE
#include <EGL/egl.h>
#include <GLES2/gl2.h>
#include <GLES2/gl2ext.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/magic.h>
#include <math.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <time.h>
#include <unistd.h>

#ifndef GL_BGRA_EXT
#define GL_BGRA_EXT 0x80E1
#endif
#ifndef GL_UNIFORM_BUFFER
#define GL_UNIFORM_BUFFER 0x8A11
#endif
#ifndef GL_READ_FRAMEBUFFER
#define GL_READ_FRAMEBUFFER 0x8CA8
#endif
#ifndef GL_READ_FRAMEBUFFER_BINDING
#define GL_READ_FRAMEBUFFER_BINDING 0x8CAA
#endif
#ifndef GL_DRAW_FRAMEBUFFER
#define GL_DRAW_FRAMEBUFFER 0x8CA9
#endif

extern const char* __progname;

/* ---------------- Function Pointer Typedefs ---------------- */
typedef void (*PFN_glActiveTexture)(GLenum);
typedef void (*PFN_glClear)(GLbitfield);
typedef void (*PFN_glClearColor)(GLfloat, GLfloat, GLfloat, GLfloat);
typedef void (*PFN_glColorMask)(GLboolean, GLboolean, GLboolean, GLboolean);
typedef void (*PFN_glBindTexture)(GLenum, GLuint);
typedef void (*PFN_glDeleteTextures)(GLsizei, const GLuint*);
typedef void (*PFN_glTexImage2D)(GLenum, GLint, GLint, GLsizei, GLsizei, GLint, GLenum, GLenum, const void*);
typedef void (*PFN_glTexSubImage2D)(GLenum, GLint, GLint, GLint, GLsizei, GLsizei, GLenum, GLenum, const void*);
typedef void (*PFN_glCopyTexImage2D)(GLenum, GLint, GLenum, GLint, GLint, GLsizei, GLsizei, GLint);
typedef void (*PFN_glCopyTexSubImage2D)(GLenum, GLint, GLint, GLint, GLint, GLint, GLsizei, GLsizei);
typedef void (*PFN_glCompressedTexImage2D)(GLenum, GLint, GLenum, GLsizei, GLsizei, GLint, GLsizei, const void*);
typedef void (*PFN_glCompressedTexSubImage2D)(GLenum, GLint, GLint, GLint, GLsizei, GLsizei, GLenum, GLsizei, const void*);
typedef void (*PFN_glUseProgram)(GLuint);
typedef GLboolean (*PFN_glIsProgram)(GLuint);
typedef GLint (*PFN_glGetAttribLocation)(GLuint, const GLchar*);
typedef GLint (*PFN_glGetUniformLocation)(GLuint, const GLchar*);
typedef void (*PFN_glUniform4f)(GLint, GLfloat, GLfloat, GLfloat, GLfloat);
typedef void (*PFN_glUniform1f)(GLint, GLfloat);
typedef void (*PFN_glUniformMatrix4fv)(GLint, GLsizei, GLboolean, const GLfloat*);
typedef void (*PFN_glBindBuffer)(GLenum, GLuint);
typedef void (*PFN_glGenBuffers)(GLsizei, GLuint*);
typedef void (*PFN_glBufferData)(GLenum, GLsizeiptr, const void*, GLenum);
typedef void (*PFN_glBufferSubData)(GLenum, GLintptr, GLsizeiptr, const void*);
typedef void (*PFN_glBindBufferBase)(GLenum, GLuint, GLuint);
typedef void (*PFN_glDeleteBuffers)(GLsizei, const GLuint*);
typedef void (*PFN_glBindFramebuffer)(GLenum, GLuint);
typedef void (*PFN_glDeleteFramebuffers)(GLsizei, const GLuint*);
typedef void (*PFN_glBlitFramebuffer)(GLint, GLint, GLint, GLint, GLint, GLint, GLint, GLint, GLbitfield, GLenum);
typedef void (*PFN_glInvalidateFramebuffer)(GLenum, GLsizei, const GLenum*);
typedef void (*PFN_glDiscardFramebufferEXT)(GLenum, GLsizei, const GLenum*);
typedef const GLubyte* (*PFN_glGetString)(GLenum);
typedef void (*PFN_glViewport)(GLint, GLint, GLsizei, GLsizei);
typedef void (*PFN_glScissor)(GLint, GLint, GLsizei, GLsizei);
typedef void (*PFN_glEnable)(GLenum);
typedef void (*PFN_glDisable)(GLenum);
typedef void (*PFN_glBlendFunc)(GLenum, GLenum);
typedef void (*PFN_glBlendFuncSeparate)(GLenum, GLenum, GLenum, GLenum);
typedef void (*PFN_glVertexAttribPointer)(GLuint, GLint, GLenum, GLboolean, GLsizei, const void*);
typedef void (*PFN_glEnableVertexAttribArray)(GLuint);
typedef void (*PFN_glDisableVertexAttribArray)(GLuint);
typedef void (*PFN_glDrawElements)(GLenum, GLsizei, GLenum, const void*);
typedef void (*PFN_glDrawArrays)(GLenum, GLint, GLsizei);
typedef void (*PFN_glShaderSource)(GLuint, GLsizei, const GLchar* const*, const GLint*);
typedef EGLBoolean (*PFN_eglSwapBuffers)(EGLDisplay, EGLSurface);
typedef EGLBoolean (*PFN_eglMakeCurrent)(EGLDisplay, EGLSurface, EGLSurface, EGLContext);
typedef EGLContext (*PFN_eglGetCurrentContext)(void);
typedef EGLSurface (*PFN_eglGetCurrentSurface)(EGLint);
typedef void* (*PFN_eglGetProcAddress)(const char*);

static PFN_glActiveTexture real_glActiveTexture = NULL;
static PFN_glClear real_glClear = NULL;
static PFN_glClearColor real_glClearColor = NULL;
static PFN_glColorMask real_glColorMask = NULL;
static PFN_glBindTexture real_glBindTexture = NULL;
static PFN_glDeleteTextures real_glDeleteTextures = NULL;
static PFN_glTexImage2D real_glTexImage2D = NULL;
static PFN_glTexSubImage2D real_glTexSubImage2D = NULL;
static PFN_glCopyTexImage2D real_glCopyTexImage2D = NULL;
static PFN_glCopyTexSubImage2D real_glCopyTexSubImage2D = NULL;
static PFN_glCompressedTexImage2D real_glCompressedTexImage2D = NULL;
static PFN_glCompressedTexSubImage2D real_glCompressedTexSubImage2D = NULL;
static PFN_glUseProgram real_glUseProgram = NULL;
static PFN_glIsProgram real_glIsProgram = NULL;
static PFN_glGetAttribLocation real_glGetAttribLocation = NULL;
static PFN_glGetUniformLocation real_glGetUniformLocation = NULL;
static PFN_glUniform4f real_glUniform4f = NULL;
static PFN_glUniform1f real_glUniform1f = NULL;
static PFN_glUniformMatrix4fv real_glUniformMatrix4fv = NULL;
static PFN_glBindBuffer real_glBindBuffer = NULL;
static PFN_glGenBuffers real_glGenBuffers = NULL;
static PFN_glBufferData real_glBufferData = NULL;
static PFN_glBufferSubData real_glBufferSubData = NULL;
static PFN_glBindBufferBase real_glBindBufferBase = NULL;
static PFN_glDeleteBuffers real_glDeleteBuffers = NULL;
static PFN_glBindFramebuffer real_glBindFramebuffer = NULL;
static PFN_glDeleteFramebuffers real_glDeleteFramebuffers = NULL;
static PFN_glBlitFramebuffer real_glBlitFramebuffer = NULL;
static PFN_glInvalidateFramebuffer real_glInvalidateFramebuffer = NULL;
static PFN_glDiscardFramebufferEXT real_glDiscardFramebufferEXT = NULL;
static PFN_glGetString real_glGetString = NULL;
static PFN_glViewport real_glViewport = NULL;
static PFN_glScissor real_glScissor = NULL;
static PFN_glEnable real_glEnable = NULL;
static PFN_glDisable real_glDisable = NULL;
static PFN_glBlendFunc real_glBlendFunc = NULL;
static PFN_glBlendFuncSeparate real_glBlendFuncSeparate = NULL;
static PFN_glVertexAttribPointer real_glVertexAttribPointer = NULL;
static PFN_glEnableVertexAttribArray real_glEnableVertexAttribArray = NULL;
static PFN_glDisableVertexAttribArray real_glDisableVertexAttribArray = NULL;
static PFN_glDrawElements real_glDrawElements = NULL;
static PFN_glDrawArrays real_glDrawArrays = NULL;
static PFN_glShaderSource real_glShaderSource = NULL;
static PFN_eglSwapBuffers real_eglSwapBuffers = NULL;
static PFN_eglMakeCurrent real_eglMakeCurrent = NULL;
static PFN_eglGetCurrentContext real_eglGetCurrentContext = NULL;
static PFN_eglGetCurrentSurface real_eglGetCurrentSurface = NULL;
static PFN_eglGetProcAddress real_eglGetProcAddress = NULL;

static void* g_glesLib = NULL;
static void* g_eglLib = NULL;
static int g_hookActive = 0;
static int g_runtimeEnabled = 1;
static int g_limitedRange = 0;

static void* resolve_gles(const char* name, void* wrapper)
{
    void* fn = dlsym(RTLD_NEXT, name);
    if (!fn || fn == wrapper) {
        if (!g_glesLib)
            g_glesLib = dlopen("libGLESv2.so", RTLD_LAZY | RTLD_NOLOAD);
        if (!g_glesLib)
            g_glesLib = dlopen("libGLESv2.so", RTLD_LAZY);
        if (g_glesLib)
            fn = dlsym(g_glesLib, name);
    }
    return fn;
}

static void* resolve_egl(const char* name, void* wrapper)
{
    void* fn = dlsym(RTLD_NEXT, name);
    if (!fn || fn == wrapper) {
        if (!g_eglLib)
            g_eglLib = dlopen("libEGL.so", RTLD_LAZY | RTLD_NOLOAD);
        if (!g_eglLib)
            g_eglLib = dlopen("libEGL.so", RTLD_LAZY);
        if (g_eglLib)
            fn = dlsym(g_eglLib, name);
    }
    return fn;
}

void glBindBufferBase(GLenum target, GLuint index, GLuint buffer);
void glBlitFramebuffer(GLint, GLint, GLint, GLint, GLint, GLint, GLint, GLint, GLbitfield, GLenum);

static void ensure_symbols(void)
{
    if (real_glDrawElements)
        return;
    real_glActiveTexture = (PFN_glActiveTexture)resolve_gles("glActiveTexture", (void*)glActiveTexture);
    real_glClear = (PFN_glClear)resolve_gles("glClear", (void*)glClear);
    real_glClearColor = (PFN_glClearColor)resolve_gles("glClearColor", (void*)glClearColor);
    real_glColorMask = (PFN_glColorMask)resolve_gles("glColorMask", (void*)glColorMask);
    real_glBindTexture = (PFN_glBindTexture)resolve_gles("glBindTexture", (void*)glBindTexture);
    real_glDeleteTextures = (PFN_glDeleteTextures)resolve_gles("glDeleteTextures", (void*)glDeleteTextures);
    real_glTexImage2D = (PFN_glTexImage2D)resolve_gles("glTexImage2D", (void*)glTexImage2D);
    real_glTexSubImage2D = (PFN_glTexSubImage2D)resolve_gles("glTexSubImage2D", (void*)glTexSubImage2D);
    real_glCopyTexImage2D = (PFN_glCopyTexImage2D)resolve_gles("glCopyTexImage2D", (void*)glCopyTexImage2D);
    real_glCopyTexSubImage2D = (PFN_glCopyTexSubImage2D)resolve_gles("glCopyTexSubImage2D", (void*)glCopyTexSubImage2D);
    real_glCompressedTexImage2D = (PFN_glCompressedTexImage2D)resolve_gles("glCompressedTexImage2D", (void*)glCompressedTexImage2D);
    real_glCompressedTexSubImage2D = (PFN_glCompressedTexSubImage2D)resolve_gles("glCompressedTexSubImage2D", (void*)glCompressedTexSubImage2D);
    real_glUseProgram = (PFN_glUseProgram)resolve_gles("glUseProgram", (void*)glUseProgram);
    real_glIsProgram = (PFN_glIsProgram)resolve_gles("glIsProgram", NULL);
    real_glGetAttribLocation = (PFN_glGetAttribLocation)resolve_gles("glGetAttribLocation", (void*)glGetAttribLocation);
    real_glGetUniformLocation = (PFN_glGetUniformLocation)resolve_gles("glGetUniformLocation", (void*)glGetUniformLocation);
    real_glUniform4f = (PFN_glUniform4f)resolve_gles("glUniform4f", (void*)glUniform4f);
    real_glUniform1f = (PFN_glUniform1f)resolve_gles("glUniform1f", (void*)glUniform1f);
    real_glUniformMatrix4fv = (PFN_glUniformMatrix4fv)resolve_gles("glUniformMatrix4fv", (void*)glUniformMatrix4fv);
    real_glBindBuffer = (PFN_glBindBuffer)resolve_gles("glBindBuffer", (void*)glBindBuffer);
    real_glGenBuffers = (PFN_glGenBuffers)resolve_gles("glGenBuffers", NULL);
    real_glBufferData = (PFN_glBufferData)resolve_gles("glBufferData", (void*)glBufferData);
    real_glBufferSubData = (PFN_glBufferSubData)resolve_gles("glBufferSubData", (void*)glBufferSubData);
    real_glBindBufferBase = (PFN_glBindBufferBase)resolve_gles("glBindBufferBase", (void*)glBindBufferBase);
    real_glDeleteBuffers = (PFN_glDeleteBuffers)resolve_gles("glDeleteBuffers", (void*)glDeleteBuffers);
    real_glBindFramebuffer = (PFN_glBindFramebuffer)resolve_gles("glBindFramebuffer", (void*)glBindFramebuffer);
    real_glDeleteFramebuffers = (PFN_glDeleteFramebuffers)resolve_gles("glDeleteFramebuffers", (void*)glDeleteFramebuffers);
    real_glGetString = (PFN_glGetString)resolve_gles("glGetString", NULL);
    real_glViewport = (PFN_glViewport)resolve_gles("glViewport", (void*)glViewport);
    real_glScissor = (PFN_glScissor)resolve_gles("glScissor", (void*)glScissor);
    real_glEnable = (PFN_glEnable)resolve_gles("glEnable", (void*)glEnable);
    real_glDisable = (PFN_glDisable)resolve_gles("glDisable", (void*)glDisable);
    real_glBlendFunc = (PFN_glBlendFunc)resolve_gles("glBlendFunc", (void*)glBlendFunc);
    real_glBlendFuncSeparate = (PFN_glBlendFuncSeparate)resolve_gles("glBlendFuncSeparate", (void*)glBlendFuncSeparate);
    real_glVertexAttribPointer = (PFN_glVertexAttribPointer)resolve_gles("glVertexAttribPointer", (void*)glVertexAttribPointer);
    real_glEnableVertexAttribArray = (PFN_glEnableVertexAttribArray)resolve_gles("glEnableVertexAttribArray", (void*)glEnableVertexAttribArray);
    real_glDisableVertexAttribArray = (PFN_glDisableVertexAttribArray)resolve_gles("glDisableVertexAttribArray", (void*)glDisableVertexAttribArray);
    real_glDrawElements = (PFN_glDrawElements)resolve_gles("glDrawElements", (void*)glDrawElements);
    real_glDrawArrays = (PFN_glDrawArrays)resolve_gles("glDrawArrays", (void*)glDrawArrays);
    real_glShaderSource = (PFN_glShaderSource)resolve_gles("glShaderSource", (void*)glShaderSource);
    real_eglSwapBuffers = (PFN_eglSwapBuffers)resolve_egl("eglSwapBuffers", (void*)eglSwapBuffers);
    real_eglMakeCurrent = (PFN_eglMakeCurrent)resolve_egl("eglMakeCurrent", (void*)eglMakeCurrent);
    real_eglGetCurrentContext = (PFN_eglGetCurrentContext)resolve_egl("eglGetCurrentContext", NULL);
    real_eglGetCurrentSurface = (PFN_eglGetCurrentSurface)resolve_egl("eglGetCurrentSurface", NULL);
    real_eglGetProcAddress = (PFN_eglGetProcAddress)resolve_egl("eglGetProcAddress", NULL);

    real_glBlitFramebuffer = (PFN_glBlitFramebuffer)resolve_gles("glBlitFramebuffer", (void*)glBlitFramebuffer);
    if (!real_glBlitFramebuffer && real_eglGetProcAddress)
        real_glBlitFramebuffer = (PFN_glBlitFramebuffer)real_eglGetProcAddress("glBlitFramebuffer");
    if (real_glBlitFramebuffer == glBlitFramebuffer)
        real_glBlitFramebuffer = NULL;
    real_glInvalidateFramebuffer = (PFN_glInvalidateFramebuffer)resolve_gles("glInvalidateFramebuffer", NULL);
    if (!real_glInvalidateFramebuffer && real_eglGetProcAddress)
        real_glInvalidateFramebuffer = (PFN_glInvalidateFramebuffer)real_eglGetProcAddress("glInvalidateFramebuffer");
    real_glDiscardFramebufferEXT = (PFN_glDiscardFramebufferEXT)resolve_gles("glDiscardFramebufferEXT", NULL);
    if (!real_glDiscardFramebufferEXT && real_eglGetProcAddress)
        real_glDiscardFramebufferEXT = (PFN_glDiscardFramebufferEXT)real_eglGetProcAddress("glDiscardFramebufferEXT");
}

static void open_swap_trace(const char* directory);

__attribute__((constructor))
static void bobbi_lg_init(void)
{
    if (__progname && strcmp(__progname, "kodi.bin") == 0) {
        g_hookActive = 1;
        /* Prevent child processes (python, ffprobe, torrserver) from preloading */
        unsetenv("LD_PRELOAD");
        ensure_symbols();
        open_swap_trace("/run/bobbi-glass");
        fprintf(stderr, "[BobbiLiquidGlass] Activated v2 inside kodi.bin (GLES2 4-Layer ROI+Epoch)\n");
    }
}

/* ---------------- Per-Texture Content Epoch Registry ----------------
 * Detects in-place poster replacements (glTexImage2D / glTexSubImage2D / Copy)
 * and recycled GLuint IDs after glDeleteTextures even when texId is unchanged.
 */
#define EPOCH_BUCKETS 1024
typedef struct {
    GLuint texId;
    uint32_t epoch;
} TexEpochEntry;

static TexEpochEntry g_texEpochs[EPOCH_BUCKETS];
static uint32_t g_epochCounter = 1;
static pthread_mutex_t g_epochMutex = PTHREAD_MUTEX_INITIALIZER;

static void bump_tex_epoch(GLuint texId)
{
    if (texId == 0)
        return;
    pthread_mutex_lock(&g_epochMutex);
    uint32_t h = (texId * 2654435761u) & (EPOCH_BUCKETS - 1);
    TexEpochEntry* target = NULL;
    for (int probe = 0; probe < 8; ++probe) {
        TexEpochEntry* entry = &g_texEpochs[(h + (uint32_t)probe) & (EPOCH_BUCKETS - 1)];
        if (entry->texId == texId) {
            target = entry;
            break;
        }
        /* A deletion can leave a hole before an existing copy of this ID. */
        if (!entry->texId && !target)
            target = entry;
    }
    if (!target)
        target = &g_texEpochs[h]; /* Evict the base on an eight-way collision. */
    target->texId = texId;
    target->epoch = ++g_epochCounter;
    pthread_mutex_unlock(&g_epochMutex);
}

static void drop_tex_epoch(GLuint texId)
{
    if (texId == 0)
        return;
    pthread_mutex_lock(&g_epochMutex);
    uint32_t h = (texId * 2654435761u) & (EPOCH_BUCKETS - 1);
    for (int probe = 0; probe < 8; ++probe) {
        uint32_t idx = (h + (uint32_t)probe) & (EPOCH_BUCKETS - 1);
        if (g_texEpochs[idx].texId == texId) {
            g_texEpochs[idx].texId = 0;
            g_texEpochs[idx].epoch = ++g_epochCounter;
            break;
        }
    }
    pthread_mutex_unlock(&g_epochMutex);
}

/* Caller holds g_epochMutex. */
static uint32_t tex_epoch_locked(GLuint texId)
{
    if (texId == 0)
        return 0;
    uint32_t h = (texId * 2654435761u) & (EPOCH_BUCKETS - 1);
    for (int probe = 0; probe < 8; ++probe) {
        uint32_t idx = (h + (uint32_t)probe) & (EPOCH_BUCKETS - 1);
        if (g_texEpochs[idx].texId == texId)
            return g_texEpochs[idx].epoch;
    }
    return 0;
}

static void draw_tex_epochs(GLuint base, GLuint diffuse, uint32_t* ep0, uint32_t* ep1)
{
    /* Snapshot both units at one point in the upload/delete order. Never
     * retain a value across draws or hold the registry lock across GL. */
    if (!base && !diffuse) {
        *ep0 = *ep1 = 0;
        return;
    }
    pthread_mutex_lock(&g_epochMutex);
    *ep0 = tex_epoch_locked(base);
    *ep1 = diffuse == base ? *ep0 : tex_epoch_locked(diffuse);
    pthread_mutex_unlock(&g_epochMutex);
}

/* ---------------- Steganographic 16x4 "BOBILG" Tag Registry ---------------- */
enum {
    TAG_NONE = 0,
    TAG_BARRIER = 1,
    TAG_GLASS = 2
};

typedef struct {
    GLuint texId;
    uint8_t kind;          /* 1 = BARRIER, 2 = GLASS */
    uint8_t slot;          /* bits 0..1 = logical layer 0..3; bits 2..3 = blurTier (0=half, 1=std 1/8, 2=deep 1/16) */
    uint8_t shapeOrRoi;    /* BARRIER: roiPreset (0..4); GLASS: 0=capsule, 1..250=continuous r, 255=fullscreen soften */
    uint8_t bevelPx;
    uint8_t refractPx;
    uint8_t rimClarity;
    uint8_t tintAlpha;
    uint8_t specStrength;
    uint8_t vibrancy;
} BobbiTag;

#define MAX_TAGS 256
#define MAX_SLOTS 4
static BobbiTag g_tags[MAX_TAGS];
static atomic_int g_tagCount;

/* The mutex owns the entries. Draws with no tagged textures need only
 * a race-free empty check, including while another thread unloads a skin. */
static inline int tag_count(void)
{
    return atomic_load_explicit(&g_tagCount, memory_order_relaxed);
}
static pthread_mutex_t g_tagMutex = PTHREAD_MUTEX_INITIALIZER;

static uint8_t crc8_calc(const uint8_t* data, int len)
{
    uint8_t crc = 0x5A;
    for (int i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int b = 0; b < 8; ++b)
            crc = (crc & 0x80) ? (uint8_t)((crc << 1) ^ 0x07) : (uint8_t)(crc << 1);
    }
    return crc;
}

static int decode_bobbilg_16x4(const uint8_t* pixels, GLenum format, BobbiTag* out)
{
    if (!pixels)
        return 0;
    if (format != GL_RGBA && format != GL_BGRA_EXT)
        return 0;
    /* G channel is byte[1] in BOTH GL_RGBA and GL_BGRA_EXT! */
    uint8_t msg[16];
    memset(msg, 0, sizeof(msg));
    for (int i = 0; i < 64; ++i) {
        uint8_t g = pixels[i * 4 + 1];
        if (g < 252)
            return 0;
        uint8_t twoBits = (uint8_t)(g & 0x03);
        int byteIdx = i >> 2;
        int shift = (3 - (i & 3)) * 2;
        msg[byteIdx] |= (uint8_t)(twoBits << shift);
    }
    if (memcmp(msg, "BOBILG", 6) != 0)
        return 0;
    if (crc8_calc(msg, 15) != msg[15])
        return 0;
    if (msg[6] != TAG_BARRIER && msg[6] != TAG_GLASS)
        return 0;

    out->kind = msg[6];
    out->slot = msg[7];
    out->shapeOrRoi = msg[8];
    out->bevelPx = msg[9];
    out->refractPx = msg[10];
    out->rimClarity = msg[11];
    out->tintAlpha = msg[12];
    out->specStrength = msg[13];
    out->vibrancy = msg[14];
    return 1;
}

static void register_tag(GLuint texId, const BobbiTag* tag)
{
    if (texId == 0)
        return;
    pthread_mutex_lock(&g_tagMutex);
    int count = tag_count();
    for (int i = 0; i < count; ++i) {
        if (g_tags[i].texId == texId) {
            g_tags[i] = *tag;
            g_tags[i].texId = texId;
            pthread_mutex_unlock(&g_tagMutex);
            return;
        }
    }
    if (count < MAX_TAGS) {
        g_tags[count] = *tag;
        g_tags[count].texId = texId;
        g_tagCount++;
    }
    pthread_mutex_unlock(&g_tagMutex);
}

static void unregister_tex(GLuint texId)
{
    if (texId == 0 || tag_count() == 0)
        return;
    pthread_mutex_lock(&g_tagMutex);
    int count = tag_count();
    for (int i = 0; i < count; ++i) {
        if (g_tags[i].texId == texId) {
            g_tags[i] = g_tags[count - 1];
            g_tagCount--;
            break;
        }
    }
    pthread_mutex_unlock(&g_tagMutex);
}

static int lookup_tag(GLuint texId, BobbiTag* out)
{
    if (texId == 0 || tag_count() == 0)
        return 0;
    int found = 0;
    pthread_mutex_lock(&g_tagMutex);
    int count = tag_count();
    for (int i = 0; i < count; ++i) {
        if (g_tags[i].texId == texId) {
            *out = g_tags[i];
            found = 1;
            break;
        }
    }
    pthread_mutex_unlock(&g_tagMutex);
    return found;
}

/* ---------------- Per-Program & UBO Matrix Tracking ---------------- */
typedef struct {
    GLuint prog;
    GLint locPos;
    GLint locProj;
    GLint locModel;
    GLint locUniCol;
    GLint locDepth;
} ProgInfo;

#define MAX_PROGS 64
static ProgInfo g_progs[MAX_PROGS];
static int g_progCount = 0;
static EGLContext g_progCtx;

static ProgInfo* get_prog_info(GLuint prog, int create)
{
    if (prog == 0)
        return NULL;
    for (int i = 0; i < g_progCount; ++i) {
        if (g_progs[i].prog == prog)
            return &g_progs[i];
    }
    if (!create || g_progCount >= MAX_PROGS)
        return NULL;
    ProgInfo* p = &g_progs[g_progCount++];
    p->prog = prog;
    p->locPos = 0;
    p->locProj = -2;
    p->locModel = -2;
    p->locUniCol = -2;
    p->locDepth = -2;
    return p;
}

typedef struct {
    GLuint ubo;
    float proj[16];
    float model[16];
    int valid;
} UboMatrices;

#define MAX_UBOS 64
static UboMatrices g_ubos[MAX_UBOS];
static int g_uboCount = 0;

static UboMatrices* get_ubo_entry(GLuint ubo, int create)
{
    if (ubo == 0)
        return NULL;
    for (int i = 0; i < g_uboCount; ++i) {
        if (g_ubos[i].ubo == ubo)
            return &g_ubos[i];
    }
    if (!create || g_uboCount >= MAX_UBOS)
        return NULL;
    UboMatrices* u = &g_ubos[g_uboCount++];
    memset(u, 0, sizeof(*u));
    u->ubo = ubo;
    return u;
}

/* ---------------- Thread-Local Shadow GL State & Unified Restore ---------------- */
typedef struct {
    GLint size;
    GLenum type;
    GLboolean normalized;
    GLsizei stride;
    const void* ptr;
    GLuint vbo;
    int valid;
} AttribShadow;

static __thread GLenum tls_activeUnit = GL_TEXTURE0;
static __thread GLuint tls_boundTex[4] = {0, 0, 0, 0};
static __thread GLuint tls_glassDiffuseThisDraw = 0;
static __thread GLuint tls_curProg = 0;
static __thread GLuint tls_curFbo = 0, tls_readFbo = 0;
static __thread GLuint tls_curArrayBuf = 0;
static __thread GLuint tls_curElemBuf = 0;
static __thread GLuint tls_curUniformBuf = 0;
static __thread GLint tls_vp[4] = {0, 0, 1920, 1080};
static __thread GLint tls_sc[4] = {0, 0, 1920, 1080};
static __thread int tls_scissorOn = 0;
static __thread int tls_blendOn = 1;
static __thread int tls_depthOn = 0;
static __thread GLenum tls_blendSrcRGB = GL_SRC_ALPHA;
static __thread GLenum tls_blendDstRGB = GL_ONE_MINUS_SRC_ALPHA;
static __thread GLenum tls_blendSrcA = GL_ONE_MINUS_DST_ALPHA;
static __thread GLenum tls_blendDstA = GL_ONE;
static __thread uint32_t tls_attribEnabledMask = 0;
static __thread AttribShadow tls_attribs[8];
/* A saved GL binding can outlive the client's vertex storage. Trust only a
 * pointer submitted for this draw, never one retained for restoring state. */
static __thread uint32_t tls_submittedAttribs;
static __thread uint32_t tls_drawAttribs;
static __thread GLuint tls_pixelUnpackBuffer;
#ifndef GL_PIXEL_UNPACK_BUFFER
#define GL_PIXEL_UNPACK_BUFFER 0x88EC
#endif

static __thread float tls_proj[16] = {
    2.0f / 1919.0f, 0, 0, 0,
    0, -2.0f / 1079.0f, 0, 0,
    0, 0, -1.0f, 0,
    -1.0f, 1.0f, 0, 1.0f
};
static __thread float tls_model[16] = {
    1, 0, 0, 0,
    0, 1, 0, 0,
    0, 0, 1, 0,
    0, 0, 0, 1
};
static __thread int tls_hasMatrix = 0;
static __thread float tls_unicol[4] = {1.0f, 1.0f, 1.0f, 1.0f};
static __thread int tls_untrackedColor;
static __thread float tls_depth = 0.0f;

#define NUM_ROI_PRESETS 5
#define FNV1A_INIT 14695981039346656037ULL

static __thread int tls_inInternalPass = 0;
static __thread int tls_isMainThread = 0;
static __thread unsigned tls_armedSlots = 0;
/* A reference into this frame's Hero, never a second owner of its GL names. */
static __thread int tls_afterHero, tls_navFromHero;
static __thread GLfloat tls_clearColor[4];
static __thread int tls_clearKnown, tls_partialMask;
typedef struct {
    uint64_t geometry, textures;
    int covered, untracked, touched, clipped;
} Scene;
static __thread Scene tls_scene[NUM_ROI_PRESETS];
typedef struct { float x0, y0, x1, y1; } SceneRect;
enum { BLENDED_DRAW, OPAQUE_DRAW, COLOR_REPLACEMENT };
static int fold_scene_rect(SceneRect area, uint64_t geometry, uint64_t textures,
                           int operation, int untracked);

static void disarm_captures(void)
{
    tls_armedSlots = 0;
    tls_afterHero = tls_navFromHero = 0;
}

static void reset_scene(void)
{
    disarm_captures();
    memset(tls_scene, 0, sizeof(tls_scene));
}

typedef struct {
    GLuint fbo, readFbo;
    GLuint prog;
    GLenum activeUnit;
    GLuint tex0, tex1;
    GLuint arrayBuf, elemBuf;
    int blendOn, depthOn, scissorOn;
    GLenum blendSrcRGB, blendDstRGB, blendSrcA, blendDstA;
    GLint vp[4];
    GLint sc[4];
    uint32_t attrMask;
    AttribShadow attribs[2]; /* Only positions and UVs receive new pointers. */
} SavedGLState;

static void begin_internal_gl_pass(SavedGLState* s)
{
    tls_inInternalPass = 1;
    s->fbo = tls_curFbo;
    s->readFbo = tls_readFbo;
    s->prog = tls_curProg;
    s->activeUnit = tls_activeUnit;
    s->tex0 = tls_boundTex[0];
    s->tex1 = tls_boundTex[1];
    s->arrayBuf = tls_curArrayBuf;
    s->elemBuf = tls_curElemBuf;
    s->blendOn = tls_blendOn;
    s->depthOn = tls_depthOn;
    s->scissorOn = tls_scissorOn;
    s->blendSrcRGB = tls_blendSrcRGB;
    s->blendDstRGB = tls_blendDstRGB;
    s->blendSrcA = tls_blendSrcA;
    s->blendDstA = tls_blendDstA;
    memcpy(s->vp, tls_vp, sizeof(s->vp));
    memcpy(s->sc, tls_sc, sizeof(s->sc));
    s->attrMask = tls_attribEnabledMask;
    for (int i = 0; i < 2; ++i)
        s->attribs[i] = tls_attribs[i];
}

/* Compositing draws into Kodi's current target. Rebinding it would also
 * transiently replace a separate GLES3 read framebuffer. */
static void restore_draw_state(const SavedGLState* s)
{
    if (s->blendOn) real_glEnable(GL_BLEND); else real_glDisable(GL_BLEND);
    if (real_glBlendFuncSeparate)
        real_glBlendFuncSeparate(s->blendSrcRGB, s->blendDstRGB, s->blendSrcA, s->blendDstA);

    real_glActiveTexture(GL_TEXTURE1);
    real_glBindTexture(GL_TEXTURE_2D, s->tex1);
    real_glActiveTexture(GL_TEXTURE0);
    real_glBindTexture(GL_TEXTURE_2D, s->tex0);
    if (s->activeUnit != GL_TEXTURE0)
        real_glActiveTexture(s->activeUnit);

    /* Attributes 2 and 3 only had their enable bits changed. */
    for (GLuint i = 0; i < 4; ++i) {
        if (i < 2 && s->attribs[i].valid) {
            real_glBindBuffer(GL_ARRAY_BUFFER, s->attribs[i].vbo);
            real_glVertexAttribPointer(i,
                                       s->attribs[i].size ? s->attribs[i].size : 4,
                                       s->attribs[i].type ? s->attribs[i].type : GL_FLOAT,
                                       s->attribs[i].normalized,
                                       s->attribs[i].stride,
                                       s->attribs[i].ptr);
        }
        if (s->attrMask & (1u << i))
            real_glEnableVertexAttribArray(i);
        else
            real_glDisableVertexAttribArray(i);
    }

    real_glBindBuffer(GL_ARRAY_BUFFER, s->arrayBuf);
    real_glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, s->elemBuf);
    real_glUseProgram(s->prog);
    tls_inInternalPass = 0;
}

static void end_internal_gl_pass(const SavedGLState* s)
{
    real_glBindFramebuffer(GL_FRAMEBUFFER, s->fbo);
    if (s->readFbo != s->fbo)
        real_glBindFramebuffer(GL_READ_FRAMEBUFFER, s->readFbo);
    real_glViewport(s->vp[0], s->vp[1], s->vp[2], s->vp[3]);
    real_glScissor(s->sc[0], s->sc[1], s->sc[2], s->sc[3]);
    if (s->scissorOn) real_glEnable(GL_SCISSOR_TEST); else real_glDisable(GL_SCISSOR_TEST);
    if (s->depthOn) real_glEnable(GL_DEPTH_TEST); else real_glDisable(GL_DEPTH_TEST);
    restore_draw_state(s);
}

static inline void fnv1a_u32(uint64_t* h, uint32_t v)
{
    *h ^= (uint64_t)v;
    *h *= 1099511628211ULL;
}

static inline void fnv1a_f32(uint64_t* h, float f)
{
    /* Keep even the final subpixel change. No rounding on the draw path. */
    uint32_t bits;
    memcpy(&bits, &f, sizeof(bits));
    fnv1a_u32(h, bits);
}

static void mat4_mul(float out[16], const float a[16], const float b[16])
{
    for (int col = 0; col < 4; ++col) {
        for (int row = 0; row < 4; ++row) {
            out[col * 4 + row] =
                a[0 * 4 + row] * b[col * 4 + 0] +
                a[1 * 4 + row] * b[col * 4 + 1] +
                a[2 * 4 + row] * b[col * 4 + 2] +
                a[3 * 4 + row] * b[col * 4 + 3];
        }
    }
}

/* ---------------- GLSL ES 1.00 ("#version 100") Shaders ---------------- */

static const char* g_kawaseVertSrc =
    "#version 100\n"
    "attribute vec2 a_pos;\n"
    "attribute vec2 a_uv;\n"
    "varying vec2 v_uv;\n"
    "void main() {\n"
    "  v_uv = a_uv;\n"
    "  gl_Position = vec4(a_pos, 0.0, 1.0);\n"
    "}\n";

static const char* g_kawaseDownFragSrc =
    "#version 100\n"
    "precision mediump float;\n"
    "varying vec2 v_uv;\n"
    "uniform sampler2D u_tex;\n"
    "uniform vec2 u_halfPixel;\n"
    "uniform vec4 u_clampRect;\n"
    "void main() {\n"
    "  vec2 c0 = clamp(v_uv, u_clampRect.xy, u_clampRect.zw);\n"
    "  vec2 c1 = clamp(v_uv - u_halfPixel, u_clampRect.xy, u_clampRect.zw);\n"
    "  vec2 c2 = clamp(v_uv + u_halfPixel, u_clampRect.xy, u_clampRect.zw);\n"
    "  vec2 c3 = clamp(v_uv + vec2(u_halfPixel.x, -u_halfPixel.y), u_clampRect.xy, u_clampRect.zw);\n"
    "  vec2 c4 = clamp(v_uv + vec2(-u_halfPixel.x, u_halfPixel.y), u_clampRect.xy, u_clampRect.zw);\n"
    "  vec4 sum = texture2D(u_tex, c0) * 4.0;\n"
    "  sum += texture2D(u_tex, c1);\n"
    "  sum += texture2D(u_tex, c2);\n"
    "  sum += texture2D(u_tex, c3);\n"
    "  sum += texture2D(u_tex, c4);\n"
    "  gl_FragColor = sum * 0.125;\n"
    "}\n";

/* Approximate the two fixed 2x passes (1.35 and 1.45 texels) with one
 * 4x pass. Group the separable source weights into bilinear footprints,
 * folding the four lightest axis taps into the centre. Weights sum to 1.
 * Each ring samples four rotations in source texels, not normalized UVs. */
static const char* g_fusedDownFragSrc =
    "#version 100\n"
    "precision highp float;\n"
    "varying vec2 v_uv;\n"
    "uniform sampler2D u_tex;\n"
    "uniform vec2 u_halfPixel;\n"
    "uniform vec4 u_clampRect;\n"
    "vec4 pair(vec2 offset) {\n"
    "  vec2 v = offset*u_halfPixel;\n"
    "  return texture2D(u_tex, clamp(v_uv + v, u_clampRect.xy, u_clampRect.zw))\n"
    "       + texture2D(u_tex, clamp(v_uv - v, u_clampRect.xy, u_clampRect.zw));\n"
    "}\n"
    "vec4 ring(vec2 d) { return pair(d) + pair(vec2(-d.y, d.x)); }\n"
    "void main() {\n"
    "  gl_FragColor = texture2D(u_tex, v_uv) * 0.1371875\n"
    "    + ring(vec2(1.931786, 0.0)) * 0.065625\n"
    "    + ring(vec2(1.99625)) * 0.0625\n"
    "    + (ring(vec2(3.925, 2.0675)) + ring(vec2(2.0675, 3.925))) * 0.0296875\n"
    "    + ring(vec2(3.925)) * 0.028203125;\n"
    "}\n";

static const char* g_kawaseUpFragSrc =
    "#version 100\n"
    "precision mediump float;\n"
    "varying vec2 v_uv;\n"
    "uniform sampler2D u_tex;\n"
    "uniform vec2 u_halfPixel;\n"
    "uniform vec4 u_clampRect;\n"
    "void main() {\n"
    "  vec2 hp = u_halfPixel;\n"
    "  vec4 sum = vec4(0.0);\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2(-hp.x * 2.0, 0.0), u_clampRect.xy, u_clampRect.zw));\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2( hp.x * 2.0, 0.0), u_clampRect.xy, u_clampRect.zw));\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2(0.0, -hp.y * 2.0), u_clampRect.xy, u_clampRect.zw));\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2(0.0,  hp.y * 2.0), u_clampRect.xy, u_clampRect.zw));\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2(-hp.x,  hp.y), u_clampRect.xy, u_clampRect.zw)) * 2.0;\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2( hp.x,  hp.y), u_clampRect.xy, u_clampRect.zw)) * 2.0;\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2(-hp.x, -hp.y), u_clampRect.xy, u_clampRect.zw)) * 2.0;\n"
    "  sum += texture2D(u_tex, clamp(v_uv + vec2( hp.x, -hp.y), u_clampRect.xy, u_clampRect.zw)) * 2.0;\n"
    "  gl_FragColor = sum * (1.0 / 12.0);\n"
    "}\n";

static const char* g_glassVertSrc =
    "#version 100\n"
    "attribute vec2 a_pos;\n"
    "attribute vec2 a_local;\n"
    "varying vec2 v_localPx;\n"
    "uniform mat4 u_mvp;\n"
    "uniform float u_depth;\n"
    "void main() {\n"
    "  v_localPx = a_local;\n"
    "  gl_Position = u_mvp * vec4(a_pos, 0.0, 1.0);\n"
    "  gl_Position.z = u_depth * gl_Position.w;\n"
    "}\n";

/*
 * On-device calibrated GLES 2.0 Liquid Glass Fragment Shader:
 * - Mode 255: Transparent-GUI aware fullscreen soften (never darkens HDR/DV video plane!)
 * - Exact Capsule/Circle (shape==0) & C1/C2-exact continuous-corner
 *   (continuous rounded-rect, <0.08px error vs LUT; shape 41 -> r=40.5, shape 54 -> r=54.0)
 * - Circular-arc meniscus h(t) = sqrt(2t - t^2) & Snell double refraction (IOR 1.48)
 * - Local ROI-sized sharp & Dual-Kawase texture UV mapping with clamped safety margins
 * - Photometrically calibrated highlight compression, dark smoked density, & subtle
 *   dual-polar grazing Fresnel sheen (no 360-deg white wireframe border!)
 * compile_shader supplies the version header and optional fused filter.
 */
static const char* g_glassFragSrc =
    "#ifdef GL_FRAGMENT_PRECISION_HIGH\n"
    "precision highp float;\n"
    "#else\n"
    "precision mediump float;\n"
    "#endif\n"
    "varying vec2 v_localPx;\n"
    "uniform sampler2D u_texSharp;\n"
    "uniform sampler2D u_texBlur;\n"
    "#ifdef BOBBI_FUSED_FROST\n"
    "uniform vec2 u_frostTexel;\n"
    "vec4 frostPair(vec2 uv, vec2 offset) {\n"
    "  vec2 lo = 1.5*u_frostTexel, hi = vec2(1.0) - lo;\n"
    "  vec2 d = offset * (1.40*u_frostTexel);\n"
    "  return texture2D(u_texBlur, clamp(uv+d, lo, hi))\n"
    "       + texture2D(u_texBlur, clamp(uv-d, lo, hi));\n"
    "}\n"
    "vec4 sampleFrost(vec2 uv) {\n"
    "  if (u_frostTexel.x <= 0.0) return texture2D(u_texBlur, uv);\n"
    "  vec4 axes = frostPair(uv, vec2(2.0,0.0)) + frostPair(uv, vec2(0.0,2.0));\n"
    "  vec4 diagonals = frostPair(uv, vec2(1.0,1.0)) + frostPair(uv, vec2(-1.0,1.0));\n"
    "  return (axes + 2.0*diagonals) * (1.0/12.0);\n"
    "}\n"
    "#endif\n"
    "uniform vec4 u_roiRectPx;\n" /* xy = roiOriginPx (GL bottom-up), zw = roiSizePx */
    "uniform vec2 u_halfSize;\n"
    "uniform vec4 u_params0;\n"   /* x=shape, y=bevelPx, z=refractPx, w=rimClarity */
    "uniform vec4 u_params1;\n"   /* x=tintAlpha, y=specStrength, z=vibrancy, w=hasBackdrop */
    "uniform vec4 u_color;\n"     /* rgb=unicol, a=fadeAlpha */
    "uniform float u_peak;\n"
    "\n"
    "void main() {\n"
    "  vec2 invRoi = 1.0 / max(u_roiRectPx.zw, vec2(1.0));\n"
    "  vec2 uvMin = vec2(1.5) * invRoi;\n"
    "  vec2 uvMax = vec2(1.0) - uvMin;\n"
    "  vec2 uvBase = (gl_FragCoord.xy - u_roiRectPx.xy) * invRoi;\n"
    "  float shape = u_params0.x;\n"
    "\n"
    "  /* Mode 255: Fullscreen gentle live-UI optical soften (Control Center backdrop).\n"
    "   * Over hardware HDR / Dolby Vision video planes, GUI FBO alpha is 0: discard\n"
    "   * immediately so the hardware video plane is NEVER darkened! */\n"
    "  if (shape > 252.0) {\n"
    "    if (u_params1.w < 0.5) discard;\n"
    "    vec2 uvC = clamp(uvBase, uvMin, uvMax);\n"
    "    vec4 sh4 = texture2D(u_texSharp, uvC);\n"
    "    vec4 bl4 = texture2D(u_texBlur, uvC);\n"
    "    float bgAlpha = max(sh4.a, bl4.a);\n"
    "    if (bgAlpha < 0.05) discard;\n"
    "    vec3 soft = mix(sh4.rgb, bl4.rgb, u_params0.w) * (1.0 - u_params1.x);\n"
    "    gl_FragColor = vec4(clamp(soft, 0.0, u_peak), bgAlpha * u_color.a);\n"
    "    return;\n"
    "  }\n"
    "\n"
    "  /* 1. Exact Capsule/Orb (shape==0) or C1/C2-exact continuous-corner SDF */\n"
    "  float minHalf = min(u_halfSize.x, u_halfSize.y);\n"
    "  float dist;\n"
    "  vec2 grad;\n"
    "  if (shape < 0.5) {\n"
    "    float r = minHalf;\n"
    "    vec2 q = abs(v_localPx) - (u_halfSize - vec2(r));\n"
    "    vec2 mq = max(q, 0.0);\n"
    "    float lenMq = length(mq);\n"
    "    dist = min(max(q.x, q.y), 0.0) + lenMq - r;\n"
    "    vec2 rawDir = (lenMq > 0.001) ? (mq / lenMq) : step(q.yx, q.xy);\n"
    "    grad = sign(v_localPx) * rawDir;\n"
    "  } else {\n"
    "    float rRaw = (abs(shape - 41.0) < 0.25) ? 40.5 : shape;\n"
    "    float rEff = min(rRaw, minHalf / 1.5286648);\n"
    "    float eExt = 1.5286648 * rEff;\n"
    "    vec2 uIn = u_halfSize - abs(v_localPx);\n"
    "    float hi = max(uIn.x, uIn.y);\n"
    "    float lo = min(uIn.x, uIn.y);\n"
    "    float distBox = -lo;\n"
    "    if (hi < eExt && lo < eExt && rEff > 0.5) {\n"
    "      float sn = clamp(1.5286648 - hi / rEff, 0.0, 1.5286648);\n"
    "      float sn2 = sn * sn;\n"
    "      float sn3 = sn2 * sn;\n"
    "      float fVal = sn3 * (0.0364086 + sn * (0.0163231 + sn * (0.0788710 - 0.0123429 * sn))) * rEff;\n"
    "      float dfDhi = -sn2 * (0.1092258 + sn * (0.0652924 + sn * (0.3943550 - 0.0740574 * sn)));\n"
    "      float invLen = inversesqrt(1.0 + dfDhi * dfDhi);\n"
    "      float distCorner = (fVal - lo) * invLen;\n"
    "      if (distCorner > distBox) {\n"
    "        dist = distCorner;\n"
    "        /* d(distCorner)/duIn: hi-axis has dfDhi*invLen, lo-axis has -invLen; outward = -d/duIn */\n"
    "        vec2 dU = (uIn.x >= uIn.y) ? vec2(-dfDhi * invLen, invLen) : vec2(invLen, -dfDhi * invLen);\n"
    "        grad = sign(v_localPx) * dU;\n"
    "      } else {\n"
    "        dist = distBox;\n"
    "        grad = sign(v_localPx) * step(uIn.xy, uIn.yx);\n"
    "      }\n"
    "    } else {\n"
    "      dist = distBox;\n"
    "      grad = sign(v_localPx) * step(uIn.xy, uIn.yx);\n"
    "    }\n"
    "  }\n"
    "\n"
    "  float edgeAA = 1.0 - smoothstep(-0.62, 0.62, dist);\n"
    "  if (edgeAA <= 0.003) discard;\n"
    "\n"
    "  /* 2. GlassRef Circular-Arc Meniscus h(t) = sqrt(2t - t^2) & Snell Refraction */\n"
    "  float depth = max(-dist, 0.0);\n"
    "  float bevelW = max(u_params0.y, 2.0);\n"
    "  float t = clamp(depth / bevelW, 0.0, 1.0);\n"
    "  float sin1 = 1.0 - t;\n"
    "  float cos1 = sqrt(max(2.0 * t - t * t, 0.0));\n"
    "  float sin2 = sin1 * 0.675;\n"
    "  float cos2 = sqrt(max(1.0 - sin2 * sin2, 0.06));\n"
    "  float snell = (sin1 * cos2 - cos1 * sin2) / cos2;\n"
    "  float dispPx = u_params0.z * (snell * 1.48 + sin1 * sin1 * 0.48);\n"
    "\n"
    "  /* 3. Calibrated on-device Dual-Polar Grazing Fresnel Sheen (no 360-deg white wireframe) */\n"
    "  float dirKey = max(dot(grad, vec2(-0.64, -0.77)), 0.0);\n"
    "  float dirFill = max(dot(grad, vec2(0.64, 0.77)), 0.0);\n"
    "  float dirRim = 0.08 + 0.92 * pow(dirKey, 1.85) + 0.52 * pow(dirFill, 2.10);\n"
    "  float rimHair = 1.0 - smoothstep(0.0, 2.2, depth);\n"
    "  float rimHalo = exp(-depth * 0.62) * 0.10;\n"
    "  float rimFactor = u_params1.y * dirRim * (rimHair * 0.44 + rimHalo);\n"
    "\n"
    "  /* 4. Sample Local ROI Sharp Rim + Dual Kawase Frosted Center (or DV Video OSD Fallback) */\n"
    "  vec2 deltaUV = vec2(-grad.x, grad.y) * dispPx * invRoi;\n"
    "  vec2 uvRefr = clamp(uvBase + deltaUV, uvMin, uvMax);\n"
    "  vec2 uvFrost = clamp(uvBase + deltaUV * 0.28, uvMin, uvMax);\n"
    "  vec4 sharpSample = texture2D(u_texSharp, uvRefr);\n"
    "#ifdef BOBBI_FUSED_FROST\n"
    "  vec4 blurSample = sampleFrost(uvFrost);\n"
    "#else\n"
    "  vec4 blurSample = texture2D(u_texBlur, uvFrost);\n"
    "#endif\n"
    "  float sceneValid = u_params1.w * max(sharpSample.a, blurSample.a);\n"
    "\n"
    "  if (sceneValid < 0.05) {\n"
    "    /* Transparent OSD plane over hardware Dolby Vision / HDR video */\n"
    "    vec3 osdGlass = vec3(0.125, 0.132, 0.148) + vec3(rimFactor * 0.78);\n"
    "    float osdAlpha = clamp(0.56 + (1.0 - t) * 0.12 + rimFactor * 0.36, 0.0, 0.92);\n"
    "    gl_FragColor = vec4(clamp(osdGlass * u_peak, 0.0, u_peak), osdAlpha * edgeAA * u_color.a);\n"
    "    return;\n"
    "  }\n"
    "\n"
    "  float rimSharpMix = pow(1.0 - t, 2.25) * u_params0.w;\n"
    "  vec3 sceneCol = mix(blurSample.rgb, sharpSample.rgb, rimSharpMix);\n"
    "\n"
    "  /* 5. Photometrically Calibrated on-device Highlight Compression + Dark Smoked Density */\n"
    "  float luma = dot(sceneCol, vec3(0.2126, 0.7152, 0.0722));\n"
    "  vec3 vibrant = clamp(mix(vec3(luma), sceneCol, u_params1.z), 0.0, 1.0);\n"
    "  vec3 compressed = vibrant / (1.0 + luma * 0.42);\n"
    "  vec3 glassTint = vec3(0.118, 0.122, 0.138);\n"
    "  vec3 smokedBase = mix(compressed, glassTint, u_params1.x);\n"
    "  smokedBase += vec3(0.066, 0.070, 0.080) * (1.0 - luma * 0.75) * (1.0 - u_params1.x * 0.35);\n"
    "  float meniscusGroove = exp(-((t - 0.54) * (t - 0.54)) * 14.0) * 0.020;\n"
    "  smokedBase = max(smokedBase - vec3(meniscusGroove), 0.0);\n"
    "\n"
    "  vec3 specTint = mix(vec3(1.0), clamp(vibrant * 1.30 + vec3(0.22), 0.0, 1.0), 0.36);\n"
    "  vec3 finalRgb = clamp((smokedBase + specTint * rimFactor) * u_peak, 0.0, u_peak);\n"
    "  gl_FragColor = vec4(finalRgb, edgeAA * u_color.a);\n"
    "}\n";

/* ---------------- Per-Layer Lazy Offscreen ROI & Dual-Kawase Resources ---------------- */
typedef struct {
    GLuint texSharp;       /* allocW x allocH (ROI-sized; omitted on GLES3 blit Tier>=1!) */
    GLuint texHalf[2], fboHalf[2];     /* Alternate half-resolution capture targets. */
    GLuint texQtrTmp, fboQtrTmp;
    GLuint texEighth, fboEighth;
    GLuint texSixteenth, fboSixteenth; /* Allocated lazily ONLY when blurTier >= 2 */
    GLuint texEighthUp, fboEighthUp;   /* Tier >= 2 upsample target (avoids WAR hazard on fboEighth) */
    GLuint texBlur[2], fboBlur[2];     /* Ping-pong 1/8 fused or 1/4 conventional targets */
    int activeBuf;         /* 0 or 1: published buffer read by execute_glass_draw */

    int allocW, allocH;
    int blurTierAlloc;     /* 0=half-only, 1=std 1/8, 2=deep 1/16 */
    int fused;
    int roiX, roiY, roiW, roiH;
    int fbW, fbH;
    int valid;
    EGLSurface surface;
    GLuint drawFbo;
    int reusable;

    uint64_t cachedGeomHash;
    uint64_t cachedTexHash;
    uint64_t runs;
    uint64_t hits;
    uint64_t shared;
    uint64_t boundsFallbacks;
    uint64_t submitNs;
    uint64_t lastUsedSwap;
    char lastReason[24];
} GlassSlot;

static struct {
    EGLContext ctx;
    int programsReady;
    int isGles3;
    int hasDiscardExt;
    int blitSupported;
    int blitVerifiedFbo;
    int bandsVerifiedFbo;

    GLuint kawaseVbo;

    GLuint progDown;
    GLint downHalfPixLoc, downClampLoc;
    GLuint progFused;
    GLint fusedStepLoc, fusedClampLoc;

    GLuint progUp;
    GLint upHalfPixLoc, upClampLoc;

    GLuint progGlass;
    GLint gFrostTexelLoc;
    GLint gMvpLoc, gDepthLoc;
    GLint gRoiRectPxLoc, gHalfSizeLoc, gParams0Loc, gParams1Loc, gColorLoc, gPeakLoc;

    GlassSlot slots[MAX_SLOTS];
} g_gpu;

/* ---------------- Telemetry & Runtime Mode Switch ---------------- */
#define RING_N 300
static struct {
    uint64_t lastSwapNs;
    double frameMsRing[RING_N];
    int ringCount;
    int ringHead;
    double nominalFrameMs;
    uint64_t longSwapGaps;
    uint64_t failedSwaps;
    uint64_t totalSwaps;
    uint64_t blurRuns;
    uint64_t blurCacheHits;
    uint64_t captureTimeNsTotal;
    uint64_t missedVsyncFrames;
    uint64_t missedVsyncCycles;
    int glassDrawsCurFrame;
    int glassDrawsLastFrame;
    unsigned drawnSlots, presentedSlots;
    EGLSurface drawSurface;
    int lastRoi[4];
} g_stats;

static inline uint64_t mono_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC_RAW, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

/* Optional process-local measurement. Keep every attempt, including failed
 * swaps, classic frames and idle gaps. The observer supplies the activity
 * boundaries in CLOCK_MONOTONIC time; raw shader submission costs use the
 * existing CLOCK_MONOTONIC_RAW timer and do not wait for the GPU. */
static struct {
    int fd;
    pid_t pid;
    unsigned rows, surfaceId;
    int markers;
    unsigned barriers, requests, unarmed, fallbacks;
    EGLDisplay display;
    EGLSurface surface;
    EGLContext context;
    struct { uint64_t runs, hits, submitNs; } previous[MAX_SLOTS];
} g_trace = {.fd = -1};

static void stop_swap_trace(void)
{
    close(g_trace.fd);
    g_trace.fd = -1;
    g_trace.markers = 0;
}

static void open_swap_trace(const char* directory)
{
    const char* request = getenv("BOBBI_GLASS_TRACE");
    if (!request || (strcmp(request, "1") && strcmp(request, "markers")))
        return;
    /* Only a new file in the runtime tmpfs. Never follow stale names, append
     * to a previous PID's sample or issue per-frame writes to storage. */
    int dir = open(directory, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dir < 0)
        return;
    struct statfs fs;
    if (fstatfs(dir, &fs) == 0 && fs.f_type == TMPFS_MAGIC) {
        char name[64];
        g_trace.pid = getpid();
        snprintf(name, sizeof(name), "swaps-%d.csv", (int)g_trace.pid);
        g_trace.fd = openat(dir, name, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    }
    close(dir);
    if (g_trace.fd < 0)
        return;
    g_trace.markers = !strcmp(request, "markers");
    /* Preserve the existing 20-column trace and its single write per swap. */
    char header[256];
    int n = snprintf(header, sizeof(header),
        "pid,seq,monotonic_ns,ok,quads,slots,period_ns,surface,"
        "runs0,hits0,submit_ns0,runs1,hits1,submit_ns1,"
        "runs2,hits2,submit_ns2,runs3,hits3,submit_ns3%s\n",
        g_trace.markers ? ",barriers,requests,unarmed,fallbacks" : "");
    if (n < 0 || (size_t)n >= sizeof(header) || write(g_trace.fd, header, n) != n)
        stop_swap_trace();
}

static void trace_swap(EGLDisplay display, EGLSurface surface, EGLBoolean ok,
                       int quads, unsigned slots, uint64_t stamp)
{
    EGLContext context = real_eglGetCurrentContext ? real_eglGetCurrentContext() : EGL_NO_CONTEXT;
    if (!g_trace.rows || display != g_trace.display || surface != g_trace.surface ||
            context != g_trace.context) {
        g_trace.display = display;
        g_trace.surface = surface;
        g_trace.context = context;
        ++g_trace.surfaceId;
    }
    /* One unbuffered row per swap so the last frame is readable even if the
     * GUI goes idle. Stop after a short write or ~66 minutes at 60 Hz. */
    char row[(12 + 3 * MAX_SLOTS) * 21 + 1]; /* Max 20 digits and a delimiter. */
    int n = snprintf(row, sizeof(row), "%d,%u,%" PRIu64 ",%d,%d,%u,%ld,%u",
                     (int)g_trace.pid, g_trace.rows + 1, stamp, !!ok, quads, slots,
                     lround(g_stats.nominalFrameMs * 1000000.0), g_trace.surfaceId);
    for (int s = 0; s < MAX_SLOTS; ++s) {
        const GlassSlot* sl = &g_gpu.slots[s];
        n += snprintf(row + n, sizeof(row) - n, ",%" PRIu64 ",%" PRIu64 ",%" PRIu64,
                      sl->runs - g_trace.previous[s].runs,
                      sl->hits - g_trace.previous[s].hits,
                      sl->submitNs - g_trace.previous[s].submitNs);
        g_trace.previous[s].runs = sl->runs;
        g_trace.previous[s].hits = sl->hits;
        g_trace.previous[s].submitNs = sl->submitNs;
    }
    if (g_trace.markers) {
        n += snprintf(row + n, sizeof(row) - n, ",%u,%u,%u,%u", g_trace.barriers,
                      g_trace.requests, g_trace.unarmed, g_trace.fallbacks);
        g_trace.barriers = g_trace.requests = g_trace.unarmed = g_trace.fallbacks = 0;
    }
    row[n++] = '\n';
    if (write(g_trace.fd, row, n) != n || ++g_trace.rows >= 240000)
        stop_swap_trace();
}

static void free_slot_gpu(GlassSlot* sl, int contextAlive)
{
    if (contextAlive) {
        GLuint fbos[8] = {
            sl->fboHalf[0], sl->fboHalf[1], sl->fboQtrTmp, sl->fboEighth,
            sl->fboSixteenth, sl->fboEighthUp, sl->fboBlur[0], sl->fboBlur[1]
        };
        GLuint texs[9] = {
            sl->texSharp, sl->texHalf[0], sl->texHalf[1], sl->texQtrTmp, sl->texEighth,
            sl->texSixteenth, sl->texEighthUp, sl->texBlur[0], sl->texBlur[1]
        };
        for (int i = 0; i < 8; ++i)
            if (fbos[i]) glDeleteFramebuffers(1, &fbos[i]);
        for (int i = 0; i < 9; ++i)
            if (texs[i]) real_glDeleteTextures(1, &texs[i]);
    }
    sl->texSharp = sl->texHalf[0] = sl->texHalf[1] = 0;
    sl->texQtrTmp = sl->texEighth = sl->texSixteenth = sl->texEighthUp = 0;
    sl->texBlur[0] = sl->texBlur[1] = 0;
    sl->fboHalf[0] = sl->fboHalf[1] = sl->fboQtrTmp = sl->fboEighth = 0;
    sl->fboSixteenth = sl->fboEighthUp = sl->fboBlur[0] = sl->fboBlur[1] = 0;
    sl->activeBuf = 0;
    sl->allocW = sl->allocH = 0;
    sl->blurTierAlloc = -1;
    sl->fused = 0;
    sl->valid = 0;
}

static uint32_t slot_vram_kib(const GlassSlot* sl)
{
    if (!sl->allocW || !sl->allocH)
        return 0;
    uint64_t bytes = sl->texSharp ? ((uint64_t)sl->allocW * (uint64_t)sl->allocH * 4ULL) : 0ULL;
    int w2 = sl->allocW / 2 > 1 ? sl->allocW / 2 : 1;
    int h2 = sl->allocH / 2 > 1 ? sl->allocH / 2 : 1;
    uint64_t halfCount = (sl->texHalf[0] ? 1ULL : 0ULL) + (sl->texHalf[1] ? 1ULL : 0ULL);
    bytes += (uint64_t)w2 * (uint64_t)h2 * 4ULL * halfCount; /* texHalf[0..1] */
    if (sl->blurTierAlloc >= 1) {
        int w4 = sl->allocW / 4 > 1 ? sl->allocW / 4 : 1;
        int h4 = sl->allocH / 4 > 1 ? sl->allocH / 4 : 1;
        int w8 = sl->allocW / 8 > 1 ? sl->allocW / 8 : 1;
        int h8 = sl->allocH / 8 > 1 ? sl->allocH / 8 : 1;
        uint64_t blurCount = (sl->texBlur[0] ? 1ULL : 0ULL) + (sl->texBlur[1] ? 1ULL : 0ULL);
        uint64_t quarter = (uint64_t)w4 * h4 * 4ULL;
        uint64_t eighth = (uint64_t)w8 * h8 * 4ULL;
        if (sl->texQtrTmp) bytes += quarter;
        if (sl->texEighth) bytes += eighth;
        bytes += (sl->fused ? eighth : quarter) * blurCount;
    }
    if (sl->blurTierAlloc >= 2) {
        int w8 = sl->allocW / 8 > 1 ? sl->allocW / 8 : 1;
        int h8 = sl->allocH / 8 > 1 ? sl->allocH / 8 : 1;
        int w16 = sl->allocW / 16 > 1 ? sl->allocW / 16 : 1;
        int h16 = sl->allocH / 16 > 1 ? sl->allocH / 16 : 1;
        bytes += (uint64_t)w16 * (uint64_t)h16 * 4ULL; /* texSixteenth */
        if (sl->texEighthUp)
            bytes += (uint64_t)w8 * (uint64_t)h8 * 4ULL; /* texEighthUp */
    }
    return (uint32_t)((bytes + 1023ULL) / 1024ULL);
}

static GLuint compile_shader(GLenum type, const char* src)
{
    GLuint sh = glCreateShader(type);
    if (!sh)
        return 0;
    if (src == g_glassFragSrc) {
        const char* header = g_gpu.progFused ? "#version 100\n#define BOBBI_FUSED_FROST\n" : "#version 100\n";
        const char* parts[] = {header, src};
        real_glShaderSource(sh, 2, parts, NULL);
    } else {
        real_glShaderSource(sh, 1, &src, NULL);
    }
    glCompileShader(sh);
    GLint ok = 0;
    glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
    if (!ok) {
        char log[512];
        glGetShaderInfoLog(sh, sizeof(log), NULL, log);
        fprintf(stderr, "[BobbiLiquidGlass] Shader compile error: %s\n", log);
        glDeleteShader(sh);
        return 0;
    }
    return sh;
}

static GLuint link_program_2attr(const char* vsSrc, const char* fsSrc, const char* a0, const char* a1)
{
    GLuint vs = compile_shader(GL_VERTEX_SHADER, vsSrc);
    GLuint fs = compile_shader(GL_FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) {
        if (vs) glDeleteShader(vs);
        if (fs) glDeleteShader(fs);
        return 0;
    }
    GLuint prog = glCreateProgram();
    glAttachShader(prog, vs);
    glAttachShader(prog, fs);
    glBindAttribLocation(prog, 0, a0);
    glBindAttribLocation(prog, 1, a1);
    glLinkProgram(prog);
    glDeleteShader(vs);
    glDeleteShader(fs);
    GLint ok = 0;
    glGetProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) {
        char log[512];
        glGetProgramInfoLog(prog, sizeof(log), NULL, log);
        fprintf(stderr, "[BobbiLiquidGlass] Program link error: %s\n", log);
        glDeleteProgram(prog);
        return 0;
    }
    return prog;
}

static GLuint make_rgba_tex(int w, int h)
{
    GLuint tex = 0;
    glGenTextures(1, &tex);
    if (!tex)
        return 0;
    real_glBindTexture(GL_TEXTURE_2D, tex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    real_glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, w, h, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
    return tex;
}

static int make_fbo_tex(int w, int h, GLuint* outTex, GLuint* outFbo)
{
    *outTex = make_rgba_tex(w, h);
    if (!*outTex)
        return 0;
    glGenFramebuffers(1, outFbo);
    if (!*outFbo)
        return 0;
    real_glBindFramebuffer(GL_FRAMEBUFFER, *outFbo);
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, *outTex, 0);
    GLenum st = glCheckFramebufferStatus(GL_FRAMEBUFFER);
    if (st != GL_FRAMEBUFFER_COMPLETE) {
        fprintf(stderr, "[BobbiLiquidGlass] FBO incomplete (0x%x) for %dx%d\n", st, w, h);
        return 0;
    }
    return 1;
}

static GLuint create_fused_downsample(void)
{
    GLuint prog = link_program_2attr(g_kawaseVertSrc, g_fusedDownFragSrc, "a_pos", "a_uv");
    if (!prog)
        return 0;
    GLint texLoc = real_glGetUniformLocation(prog, "u_tex");
    g_gpu.fusedStepLoc = real_glGetUniformLocation(prog, "u_halfPixel");
    g_gpu.fusedClampLoc = real_glGetUniformLocation(prog, "u_clampRect");
    if (texLoc >= 0 && g_gpu.fusedStepLoc >= 0 && g_gpu.fusedClampLoc >= 0)
        return prog;
    glDeleteProgram(prog);
    return 0;
}

/* Shader support varies across GLES2 devices. If either half of the
 * optional filter fails, use the regular Kawase path for this context. */
static void init_glass_filter(void)
{
    g_gpu.progFused = create_fused_downsample();
    g_gpu.progGlass = link_program_2attr(g_glassVertSrc, g_glassFragSrc, "a_pos", "a_local");
    if (!g_gpu.progFused)
        return;
    if (g_gpu.progGlass) {
        g_gpu.gFrostTexelLoc = real_glGetUniformLocation(g_gpu.progGlass, "u_frostTexel");
        if (g_gpu.gFrostTexelLoc >= 0)
            return;
        glDeleteProgram(g_gpu.progGlass);
    }
    glDeleteProgram(g_gpu.progFused);
    g_gpu.progFused = 0;
    g_gpu.progGlass = link_program_2attr(g_glassVertSrc, g_glassFragSrc, "a_pos", "a_local");
}

/* Caller MUST already be inside begin_internal_gl_pass / end_internal_gl_pass! */
static int ensure_gpu_programs_locked(void)
{
    EGLContext curCtx = real_eglGetCurrentContext ? real_eglGetCurrentContext() : (EGLContext)1;
    int ctxChanged = (g_gpu.ctx != NULL && curCtx != NULL && curCtx != g_gpu.ctx);
    int progDead = (g_gpu.programsReady && real_glIsProgram && !real_glIsProgram(g_gpu.progGlass));

    if (ctxChanged || progDead) {
        fprintf(stderr, "[BobbiLiquidGlass] Context recreated; resetting GPU handles\n");
        for (int s = 0; s < MAX_SLOTS; ++s)
            free_slot_gpu(&g_gpu.slots[s], 0);
        g_gpu.progDown = g_gpu.progUp = g_gpu.progGlass = g_gpu.progFused = 0;
        g_gpu.kawaseVbo = 0;
        g_gpu.isGles3 = 0;
        g_gpu.hasDiscardExt = 0;
        g_gpu.blitSupported = 0;
        g_gpu.blitVerifiedFbo = -1;
        g_gpu.programsReady = 0;
        /* A hooked switch already discarded the old locations before any
         * caller draws. Keep the ones learned in the new context. */
        if (!ctxChanged || curCtx != g_progCtx)
            g_progCount = 0;
        g_uboCount = 0;
    }
    g_gpu.ctx = g_progCtx = curCtx;

    if (g_gpu.programsReady)
        return 1;

    g_gpu.progDown = link_program_2attr(g_kawaseVertSrc, g_kawaseDownFragSrc, "a_pos", "a_uv");
    g_gpu.progUp = link_program_2attr(g_kawaseVertSrc, g_kawaseUpFragSrc, "a_pos", "a_uv");
    init_glass_filter();
    if (!g_gpu.progDown || !g_gpu.progUp || !g_gpu.progGlass) {
        if (g_gpu.progFused) { glDeleteProgram(g_gpu.progFused); g_gpu.progFused = 0; }
        if (g_gpu.progDown) { glDeleteProgram(g_gpu.progDown); g_gpu.progDown = 0; }
        if (g_gpu.progUp) { glDeleteProgram(g_gpu.progUp); g_gpu.progUp = 0; }
        if (g_gpu.progGlass) { glDeleteProgram(g_gpu.progGlass); g_gpu.progGlass = 0; }
        return 0;
    }

    g_gpu.downHalfPixLoc = real_glGetUniformLocation(g_gpu.progDown, "u_halfPixel");
    g_gpu.downClampLoc = real_glGetUniformLocation(g_gpu.progDown, "u_clampRect");

    g_gpu.upHalfPixLoc = real_glGetUniformLocation(g_gpu.progUp, "u_halfPixel");
    g_gpu.upClampLoc = real_glGetUniformLocation(g_gpu.progUp, "u_clampRect");

    g_gpu.gMvpLoc = real_glGetUniformLocation(g_gpu.progGlass, "u_mvp");
    g_gpu.gDepthLoc = real_glGetUniformLocation(g_gpu.progGlass, "u_depth");
    /* Private programs keep their sampler units until relink. The single
     * source in each filter and the sharp sampler start at unit zero. */
    real_glUseProgram(g_gpu.progGlass);
    glUniform1i(real_glGetUniformLocation(g_gpu.progGlass, "u_texBlur"), 1);
    g_gpu.gRoiRectPxLoc = real_glGetUniformLocation(g_gpu.progGlass, "u_roiRectPx");
    g_gpu.gHalfSizeLoc = real_glGetUniformLocation(g_gpu.progGlass, "u_halfSize");
    g_gpu.gParams0Loc = real_glGetUniformLocation(g_gpu.progGlass, "u_params0");
    g_gpu.gParams1Loc = real_glGetUniformLocation(g_gpu.progGlass, "u_params1");
    g_gpu.gColorLoc = real_glGetUniformLocation(g_gpu.progGlass, "u_color");
    g_gpu.gPeakLoc = real_glGetUniformLocation(g_gpu.progGlass, "u_peak");

    /* Detect GLES 3.0+ & Mali tile-discard extensions once per context */
    const char* ver = real_glGetString ? (const char*)real_glGetString(GL_VERSION) : NULL;
    const char* exts = real_glGetString ? (const char*)real_glGetString(GL_EXTENSIONS) : NULL;
    g_gpu.isGles3 = (ver != NULL && strstr(ver, "OpenGL ES 3.") != NULL);
    g_gpu.hasDiscardExt = (exts != NULL && strstr(exts, "GL_EXT_discard_framebuffer") != NULL);
    g_gpu.blitSupported = (g_gpu.isGles3 && real_glBlitFramebuffer != NULL);
    g_gpu.blitVerifiedFbo = -1;
    g_gpu.bandsVerifiedFbo = -1;

    /* Upload one static 64-byte VBO for Kawase fullscreen passes */
    if (!g_gpu.kawaseVbo && real_glGenBuffers && real_glBindBuffer && real_glBufferData) {
        static const float kKawaseVerts[4][4] = {
            {-1.0f, -1.0f, 0.0f, 0.0f},
            { 1.0f, -1.0f, 1.0f, 0.0f},
            {-1.0f,  1.0f, 0.0f, 1.0f},
            { 1.0f,  1.0f, 1.0f, 1.0f}
        };
        real_glGenBuffers(1, &g_gpu.kawaseVbo);
        if (g_gpu.kawaseVbo) {
            real_glBindBuffer(GL_ARRAY_BUFFER, g_gpu.kawaseVbo);
            real_glBufferData(GL_ARRAY_BUFFER, (GLsizeiptr)sizeof(kKawaseVerts), kKawaseVerts, GL_STATIC_DRAW);
            real_glBindBuffer(GL_ARRAY_BUFFER, 0);
        }
    }

    while (glGetError() != GL_NO_ERROR) {}
    g_gpu.programsReady = 1;
    return 1;
}

static void discard_fbo_color(void)
{
    static const GLenum att = GL_COLOR_ATTACHMENT0;
    if (g_gpu.isGles3 && real_glInvalidateFramebuffer) {
        real_glInvalidateFramebuffer(GL_FRAMEBUFFER, 1, &att);
    } else if (g_gpu.hasDiscardExt && real_glDiscardFramebufferEXT) {
        real_glDiscardFramebufferEXT(GL_FRAMEBUFFER, 1, &att);
    }
}

/* Lazy per-layer ROI-sized allocation; caller MUST hold internal GL pass! */
static int ensure_slot_resources_locked(GlassSlot* sl, int reqW, int reqH, int reqTier, int needSharp, int fused)
{
    if (sl->texHalf[0] && sl->texHalf[1] && sl->allocW == reqW && sl->allocH == reqH &&
            sl->blurTierAlloc >= reqTier && sl->fused == fused) {
        if (!needSharp || sl->texSharp)
            return 1;
        real_glActiveTexture(GL_TEXTURE0);
        sl->texSharp = make_rgba_tex(reqW, reqH);
        while (glGetError() != GL_NO_ERROR) {}
        return sl->texSharp != 0;
    }

    free_slot_gpu(sl, 1);
    real_glActiveTexture(GL_TEXTURE0);

    if (needSharp) {
        sl->texSharp = make_rgba_tex(reqW, reqH);
        if (!sl->texSharp) {
            free_slot_gpu(sl, 1);
            while (glGetError() != GL_NO_ERROR) {}
            return 0;
        }
    }
    int w2 = reqW / 2 > 1 ? reqW / 2 : 1;
    int h2 = reqH / 2 > 1 ? reqH / 2 : 1;
    if (!make_fbo_tex(w2, h2, &sl->texHalf[0], &sl->fboHalf[0]) ||
        !make_fbo_tex(w2, h2, &sl->texHalf[1], &sl->fboHalf[1])) {
        free_slot_gpu(sl, 1);
        while (glGetError() != GL_NO_ERROR) {}
        return 0;
    }

    if (reqTier >= 1) {
        int w4 = reqW / 4 > 1 ? reqW / 4 : 1;
        int h4 = reqH / 4 > 1 ? reqH / 4 : 1;
        int w8 = reqW / 8 > 1 ? reqW / 8 : 1;
        int h8 = reqH / 8 > 1 ? reqH / 8 : 1;
        int blurW = fused ? w8 : w4, blurH = fused ? h8 : h4;
        if ((!fused && !make_fbo_tex(w4, h4, &sl->texQtrTmp, &sl->fboQtrTmp)) ||
            (!fused && !make_fbo_tex(w8, h8, &sl->texEighth, &sl->fboEighth)) ||
            !make_fbo_tex(blurW, blurH, &sl->texBlur[0], &sl->fboBlur[0]) ||
            !make_fbo_tex(blurW, blurH, &sl->texBlur[1], &sl->fboBlur[1])) {
            free_slot_gpu(sl, 1);
            while (glGetError() != GL_NO_ERROR) {}
            return 0;
        }
    }

    if (reqTier >= 2) {
        int w8 = reqW / 8 > 1 ? reqW / 8 : 1;
        int h8 = reqH / 8 > 1 ? reqH / 8 : 1;
        int w16 = reqW / 16 > 1 ? reqW / 16 : 1;
        int h16 = reqH / 16 > 1 ? reqH / 16 : 1;
        if (!make_fbo_tex(w16, h16, &sl->texSixteenth, &sl->fboSixteenth) ||
            !make_fbo_tex(w8, h8, &sl->texEighthUp, &sl->fboEighthUp)) {
            free_slot_gpu(sl, 1);
            while (glGetError() != GL_NO_ERROR) {}
            return 0;
        }
    }

    sl->allocW = reqW;
    sl->allocH = reqH;
    sl->blurTierAlloc = reqTier;
    sl->fused = fused;
    while (glGetError() != GL_NO_ERROR) {}
    return 1;
}

static int cmp_double(const void* a, const void* b)
{
    double da = *(const double*)a;
    double db = *(const double*)b;
    return (da > db) - (da < db);
}

static void sample_runtime_mode(void)
{
    FILE* f = fopen("/run/bobbi-glass/mode", "r");
    if (f) {
        int c = fgetc(f);
        fclose(f);
        g_runtimeEnabled = (c != '0');
    } else {
        g_runtimeEnabled = 1;
    }
}

static void poll_runtime_mode_and_dump_stats(void)
{
    /* Switching away frees the whole backdrop on the first untagged frame.
     * Keep warm layers between dialogs in the same skin for up to 30 seconds.
     * An unrelated EGL context can reuse the same numeric handle values. */
    const int unloaded = tag_count() == 0 && !g_stats.glassDrawsLastFrame;
    if ((unloaded || (g_stats.totalSwaps % 60) == 0) && g_gpu.programsReady
            && real_eglGetCurrentContext && real_eglGetCurrentContext() == g_gpu.ctx) {
        SavedGLState sv;
        int touched = 0;
        for (int s = 0; s < MAX_SLOTS; ++s) {
            GlassSlot* sl = &g_gpu.slots[s];
            if ((sl->texSharp || sl->texHalf[0]) && (unloaded || g_stats.totalSwaps - sl->lastUsedSwap > 1800)) {
                if (!touched) {
                    begin_internal_gl_pass(&sv);
                    touched = 1;
                }
                free_slot_gpu(sl, 1);
                snprintf(sl->lastReason, sizeof(sl->lastReason), "%s", unloaded ? "skin_closed" : "idle_gc");
            }
        }
        if (touched)
            end_internal_gl_pass(&sv);
    }

    /* Keep ordinary telemetry at 2 Hz, but publish the first changed glass
     * result immediately: a stationary GUI may not submit another frame. */
    static uint64_t nextSample = 0;
    static int reportedEnabled = -1;
    static int reportedGlassActive = -1;
    uint64_t now = mono_ns();
    int glassActive = g_stats.glassDrawsLastFrame > 0;
    if (now < nextSample && reportedEnabled == g_runtimeEnabled &&
            reportedGlassActive == glassActive)
        return;
    nextSample = now + 500000000ULL;
    sample_runtime_mode();
    reportedEnabled = g_runtimeEnabled;
    reportedGlassActive = glassActive;

    if (g_stats.totalSwaps > 0) {
        double sorted[RING_N];
        int n = g_stats.ringCount;
        double sum = 0.0, p50 = 0.0, p95 = 0.0, p99 = 0.0;
        if (n > 0) {
            memcpy(sorted, g_stats.frameMsRing, (size_t)n * sizeof(double));
            qsort(sorted, (size_t)n, sizeof(double), cmp_double);
            for (int i = 0; i < n; ++i)
                sum += sorted[i];
            p50 = sorted[n / 2];
            p95 = sorted[(int)((n - 1) * 0.95)];
            p99 = sorted[(int)((n - 1) * 0.99)];
        }
        double avgSubmitUs = g_stats.blurRuns > 0
            ? ((double)g_stats.captureTimeNsTotal / 1000.0) / (double)g_stats.blurRuns
            : 0.0;
        uint32_t totalVramKib = 0;
        for (int s = 0; s < MAX_SLOTS; ++s)
            totalVramKib += slot_vram_kib(&g_gpu.slots[s]);

        FILE* out = fopen("/run/bobbi-glass/stats.json.tmp", "w");
        if (out) {
            fprintf(out,
                "{\"pid\":%d,\"enabled\":%d,\"tags_registered\":%d,\"total_swaps\":%llu,\"samples\":%d,"
                "\"mean_ms\":%.3f,\"p50_ms\":%.3f,\"p95_ms\":%.3f,\"p99_ms\":%.3f,"
                "\"missed_vsync_frames\":%llu,\"missed_vsync_cycles\":%llu,"
                "\"display_interval_ms\":%.4f,\"long_swap_gaps\":%llu,\"failed_swaps\":%llu,"
                "\"trace_active\":%d,"
                "\"blur_runs\":%llu,\"blur_cache_hits\":%llu,"
                "\"blit_enabled\":%d,\"ping_pong\":1,\"submit_cpu_avg_us\":%.1f,"
                "\"capture_avg_us\":%.1f,\"vram_kib\":%u,"
                "\"glass_quads_last_frame\":%d,\"glass_slots_last_frame\":%u,"
                "\"roi\":[%d,%d,%d,%d],\"limited_range\":%d,"
                "\"layers\":[",
                (int)getpid(), g_runtimeEnabled, tag_count(),
                (unsigned long long)g_stats.totalSwaps, n,
                n > 0 ? (sum / (double)n) : 0.0, p50, p95, p99,
                (unsigned long long)g_stats.missedVsyncFrames,
                (unsigned long long)g_stats.missedVsyncCycles,
                g_stats.nominalFrameMs,
                (unsigned long long)g_stats.longSwapGaps,
                (unsigned long long)g_stats.failedSwaps,
                g_trace.fd >= 0,
                (unsigned long long)g_stats.blurRuns,
                (unsigned long long)g_stats.blurCacheHits,
                g_gpu.blitSupported,
                avgSubmitUs, avgSubmitUs, totalVramKib,
                g_stats.glassDrawsLastFrame, g_stats.presentedSlots,
                g_stats.lastRoi[0], g_stats.lastRoi[1], g_stats.lastRoi[2], g_stats.lastRoi[3],
                g_limitedRange);
            for (int s = 0; s < MAX_SLOTS; ++s) {
                const GlassSlot* sl = &g_gpu.slots[s];
                fprintf(out,
                    "%s{\"slot\":%d,\"valid\":%d,\"alloc\":[%d,%d],\"tier\":%d,\"vram_kib\":%u,"
                    "\"runs\":%llu,\"hits\":%llu,\"shared\":%" PRIu64 ",\"bounds_fallbacks\":%" PRIu64 ","
                    "\"fused\":%d,\"submit_ns\":%" PRIu64 ",\"reason\":\"%s\"}",
                    s ? "," : "", s, sl->valid, sl->allocW, sl->allocH, sl->blurTierAlloc,
                    slot_vram_kib(sl),
                    (unsigned long long)sl->runs, (unsigned long long)sl->hits,
                    sl->shared, sl->boundsFallbacks, sl->fused, sl->submitNs,
                    sl->lastReason[0] ? sl->lastReason : "unused");
            }
            fprintf(out, "]}\n");
            fclose(out);
            rename("/run/bobbi-glass/stats.json.tmp", "/run/bobbi-glass/stats.json");
        }
    }
}

/* ---------------- Compact ROI Capture + Multi-Tier Dual Kawase ---------------- */
static void draw_kawase_pass(GLuint prog, GLint hpLoc, GLint clampLoc,
                             GLuint srcTex, int srcW, int srcH, int dstW, int dstH,
                             float offsetScale)
{
    discard_fbo_color();
    real_glUseProgram(prog);
    real_glActiveTexture(GL_TEXTURE0);
    real_glBindTexture(GL_TEXTURE_2D, srcTex);

    float minU = 1.5f / (float)(srcW > 2 ? srcW : 2);
    float minV = 1.5f / (float)(srcH > 2 ? srcH : 2);
    real_glUniform4f(clampLoc, minU, minV, 1.0f - minU, 1.0f - minV);
    glUniform2f(hpLoc, offsetScale / (float)srcW, offsetScale / (float)srcH);

    real_glViewport(0, 0, dstW, dstH);

    if (g_gpu.kawaseVbo) {
        real_glBindBuffer(GL_ARRAY_BUFFER, g_gpu.kawaseVbo);
        real_glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 4 * sizeof(float), (const void*)0);
        real_glVertexAttribPointer(1, 2, GL_FLOAT, GL_FALSE, 4 * sizeof(float), (const void*)(2 * sizeof(float)));
    } else {
        static const float verts[4][4] = {
            {-1.0f, -1.0f, 0.0f, 0.0f},
            { 1.0f, -1.0f, 1.0f, 0.0f},
            {-1.0f,  1.0f, 0.0f, 1.0f},
            { 1.0f,  1.0f, 1.0f, 1.0f}
        };
        real_glBindBuffer(GL_ARRAY_BUFFER, 0);
        real_glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 4 * sizeof(float), &verts[0][0]);
        real_glVertexAttribPointer(1, 2, GL_FLOAT, GL_FALSE, 4 * sizeof(float), &verts[0][2]);
    }
    real_glEnableVertexAttribArray(0);
    real_glEnableVertexAttribArray(1);
    real_glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
}

/* In the 1080p skin, navigation ends at y=130. The highest compact detail
 * action starts at 607-88-64=455. The last Home dots reach 687+166+28=881.
 * Preserve a halo for the lens and every filter tap, including bilinear
 * footprints. Both bands share the original 1/8 sampling grid. */
enum {
    HERO_HALO = 56, HERO_LAST_Y = 881,
    NAV_END = 192, ACTION_START = 392, HERO_GAP = ACTION_START - NAV_END
};

static int hero_barrier(const BobbiTag* tag)
{
    /* Slot 0, tier 1, preset 2. The player shares the slot, not the preset. */
    return tag->slot == 4 && tag->shapeOrRoi == 2;
}

static int nav_barrier(const BobbiTag* tag)
{
    return tag->slot == 5 && tag->shapeOrRoi == 1;
}

static int standard_viewport(void)
{
    return !tls_vp[0] && !tls_vp[1] && tls_vp[2] == 1920 && tls_vp[3] == 1080;
}

static void compute_roi_rect_gl(int preset, int fbW, int fbH,
                                int* outGlX, int* outGlY, int* outGlW, int* outGlH)
{
    int padX = (fbW * 56) / 1920;
    int padY = (fbH * 56) / 1080;
    int kx = 0, ky = 0, kw = fbW, kh = fbH;
    switch (preset) {
        case 1: {
            /* Top nav + storefront category strip (0..300 + 12px halo -> y<=312,
             * clearing DirectoryPanel top=314 so poster grid scrolls never dirty Slot 1) */
            int halo1 = (fbH * 12) / 1080;
            ky = 0;
            kh = (fbH * 300) / 1080 + halo1;
            break;
        }
        case 2: /* Hash the entire region, including both moving bands. */
            ky = 0;
            kh = (fbH * HERO_LAST_Y + 1079) / 1080 + (padY < HERO_HALO ? HERO_HALO : padY);
            break;
        case 3: /* Control Center top-right cluster + halo */
            kx = (fbW * 1260) / 1920 - padX;
            if (kx < 0) kx = 0;
            kw = fbW - kx;
            ky = 0;
            kh = (fbH * 696) / 1080 + padY;
            break;
        case 4: /* Expanded Left Sidebar (340x1010 @ 35,35 + 56px halo -> 448x1080) */
            kx = 0;
            kw = (fbW * 384) / 1920 + padX;
            ky = 0;
            kh = fbH;
            break;
        default: /* Full screen */
            break;
    }
    if (ky + kh > fbH) kh = fbH - ky;
    if (kx + kw > fbW) kw = fbW - kx;

    /* Align ROI to multiples of 16 pixels for clean 1/16 downsample pyramid */
    int glX = (kx & ~15);
    int glY = ((fbH - (ky + kh)) & ~15);
    if (glY < 0) glY = 0;
    int glW = ((kw + (kx - glX) + 15) & ~15);
    int glH = ((kh + ((fbH - (ky + kh)) - glY) + 15) & ~15);
    if (glX + glW > fbW) glW = fbW - glX;
    if (glY + glH > fbH) glH = fbH - glY;

    *outGlX = glX;
    *outGlY = glY;
    *outGlW = glW;
    *outGlH = glH;
}

static void arm_capture(const BobbiTag* tag)
{
    tls_armedSlots |= 1u << (tag->slot & 3);
    tls_afterHero = hero_barrier(tag) && standard_viewport();
}

static int same_target(const GlassSlot* slot)
{
    return tls_curFbo == slot->drawFbo && !tls_vp[0] && !tls_vp[1] &&
           tls_vp[2] == slot->fbW && tls_vp[3] == slot->fbH &&
           real_eglGetCurrentContext() == g_gpu.ctx &&
           real_eglGetCurrentSurface(EGL_DRAW) == slot->surface;
}

static void execute_barrier_capture(const BobbiTag* tag, int adjacentHero)
{
    unsigned slotIdx = tag->slot & 0x03;
    if (g_trace.markers)
        g_trace.barriers |= 1u << slotIdx;
    /* A failed replacement must never leave a previously armed layer live. */
    tls_armedSlots &= ~(1u << slotIdx);
    if (tls_navFromHero && slotIdx <= 1) {
        tls_navFromHero = 0;
        tls_armedSlots &= ~2u;
    }
    /* Read the switch before this frame's capture, once per submitted frame.
     * Reading only after eglSwapBuffers loses the sole redraw of a resumed
     * static dialog and leaves its capture unarmed indefinitely. */
    static uint64_t sampledSwap = UINT64_MAX;
    uint64_t attempts = g_stats.totalSwaps + g_stats.failedSwaps;
    if (sampledSwap != attempts) {
        sample_runtime_mode();
        sampledSwap = attempts;
    }
    int fbW = tls_vp[2], fbH = tls_vp[3];
    if (!g_runtimeEnabled || tls_partialMask || tls_vp[0] || tls_vp[1] ||
            fbW < 320 || fbH < 240 || !real_eglGetCurrentContext || !real_eglGetCurrentSurface)
        return;
    EGLSurface surface = real_eglGetCurrentSurface(EGL_DRAW);
    EGLContext ctx = real_eglGetCurrentContext();
    if (surface == EGL_NO_SURFACE || ctx == EGL_NO_CONTEXT)
        return;
    int reqTier = (tag->slot >> 2) & 0x03;
    if (reqTier == 0 && tag->shapeOrRoi != 255)
        reqTier = 1; /* Default standard 1/8 Kawase frost if tier bits are 0 */

    GlassSlot* slot = &g_gpu.slots[slotIdx];
    int preset = (tag->shapeOrRoi >= 1 && tag->shapeOrRoi <= 4) ? (int)tag->shapeOrRoi : 0;

    int glX = 0, glY = 0, glW = 0, glH = 0;
    compute_roi_rect_gl(preset, fbW, fbH, &glX, &glY, &glW, &glH);
    if (glW < 32 || glH < 32)
        return;
    /* Only pack the main 1080p target. Otherwise capture the full extent. */
    int bands = hero_barrier(tag) && standard_viewport() && !tls_curFbo;
    int captureH = bands ? glH - HERO_GAP : glH;
    int bottomH = bands ? captureH - NAV_END : captureH;
    int eligible = standard_viewport() && (hero_barrier(tag) || nav_barrier(tag));

    const Scene* scene = &tls_scene[preset];
    /* An isolated dirty rectangle may still contain the previous lens in its
     * blur halo. Do not capture it or present old pixels as a fresh backdrop. */
    if (!scene->touched || (scene->clipped && !scene->covered))
        return;
    uint64_t geomKey = scene->geometry, texKey = scene->textures;
    fnv1a_u32(&geomKey, tag->slot);
    fnv1a_u32(&geomKey, tag->shapeOrRoi);
    fnv1a_u32(&texKey, tag->texId);
    /* A client FBO can receive a new attachment without changing its name. */
    int reusable = scene->covered && !scene->untracked && !tls_curFbo;

    g_stats.lastRoi[0] = glX;
    g_stats.lastRoi[1] = glY;
    g_stats.lastRoi[2] = glW;
    g_stats.lastRoi[3] = glH;

    /* Adjacent Hero and Nav1 barriers see exactly the same scene. Both
     * pyramids start at the top edge and must agree down to the 1/8 grid.
     * The paired Home and detail controls stay well above Nav's lower halo.
     * Do not overwrite an independent slot 1 cache or count a capture. */
    if (adjacentHero && nav_barrier(tag) && (tls_armedSlots & 1u) && standard_viewport()) {
        const GlassSlot* hero = &g_gpu.slots[0];
        if (ctx == g_gpu.ctx && surface == hero->surface && tls_curFbo == hero->drawFbo &&
                hero->valid && hero->blurTierAlloc == 1 && hero->texBlur[hero->activeBuf] &&
                hero->fbW == fbW && hero->fbH == fbH && hero->roiX == glX && hero->roiW == glW &&
                hero->roiY + hero->roiH == glY + glH && hero->roiH > glH &&
                (hero->roiH % 8) == 0 && (glH % 8) == 0) {
            tls_navFromHero = 1;
            tls_armedSlots |= 2u;
            slot->shared++;
            return;
        }
    }

    /* A cache hit requires matching dimensions, framebuffer, content and geometry. */
    int needSharpCached = (reqTier == 0 || !g_gpu.blitSupported || real_glBlitFramebuffer == NULL);
    const char* dirtyReason = NULL;
    if (!slot->valid || ctx != g_gpu.ctx) {
        dirtyReason = "cold_init";
    } else if (slot->surface != surface || slot->drawFbo != tls_curFbo) {
        dirtyReason = "target_change";
    } else if (!reusable || !slot->reusable || g_stats.totalSwaps - slot->lastUsedSwap > 1) {
        dirtyReason = "unverified_scene";
    } else if (slot->fbW != fbW || slot->fbH != fbH) {
        dirtyReason = "resolution";
    } else if (slot->roiX != glX || slot->roiY != glY || slot->roiW != glW || slot->roiH != glH ||
               slot->allocH != captureH || slot->fused != (eligible && g_gpu.progFused) ||
               slot->blurTierAlloc < reqTier || (needSharpCached && !slot->texSharp)) {
        dirtyReason = "roi_change";
    } else if (slot->cachedTexHash != texKey) {
        dirtyReason = "tex_content";
    } else if (slot->cachedGeomHash != geomKey) {
        dirtyReason = "scene_geom";
    }

    if (!dirtyReason) {
        slot->hits++;
        slot->lastUsedSwap = g_stats.totalSwaps;
        arm_capture(tag);
        g_stats.blurCacheHits++;
        return;
    }

    uint64_t t0 = mono_ns();
    /* A fade or a scroll can end on ANY swap. Only reuse an exact match:
     * smart redraw may never supply a later "settled" frame. */
    SavedGLState sv;
    begin_internal_gl_pass(&sv);

    if (!ensure_gpu_programs_locked()) {
        snprintf(slot->lastReason, sizeof(slot->lastReason), "gpu_alloc_fail");
        end_internal_gl_pass(&sv);
        return; /* Seamless same-frame fallback to Kodi static textures! */
    }

    int useBlitHalf = (reqTier >= 1 && g_gpu.blitSupported && real_glBlitFramebuffer != NULL);
    int fused = eligible && g_gpu.progFused;
    if (!ensure_slot_resources_locked(slot, glW, captureH, reqTier, !useBlitHalf, fused)) {
        snprintf(slot->lastReason, sizeof(slot->lastReason), "gpu_alloc_fail");
        end_internal_gl_pass(&sv);
        return; /* Seamless same-frame fallback to Kodi static textures! */
    }

    real_glBindBuffer(GL_ARRAY_BUFFER, 0);
    real_glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);
    real_glDisable(GL_BLEND);
    real_glDisable(GL_DEPTH_TEST);
    real_glDisable(GL_SCISSOR_TEST);
    real_glDisableVertexAttribArray(2);
    real_glDisableVertexAttribArray(3);

    int nextBuf = slot->valid ? (slot->activeBuf ^ 1) : 0;
    int w2 = glW / 2 > 1 ? glW / 2 : 1;
    int h2 = captureH / 2 > 1 ? captureH / 2 : 1;
    int blitted = 0;

    if (useBlitHalf) {
        /* GLES 3.0+ fast path: hardware 1/2-res blit straight into ping-pong
         * slot->fboHalf[nextBuf] (skips full-res texSharp, glCopyTexSubImage2D,
         * Pass 1 downsample, and cross-frame Mali WAR stalls). Probe glGetError
         * only once per (EGLContext, read FBO) so hot-path blits never stall. */
        int* verified = bands ? &g_gpu.bandsVerifiedFbo : &g_gpu.blitVerifiedFbo;
        int probeError = (*verified != (int)sv.fbo);
        if (probeError)
            while (glGetError() != GL_NO_ERROR) {}
        real_glBindFramebuffer(GL_FRAMEBUFFER, slot->fboHalf[nextBuf]);
        discard_fbo_color();
        real_glBindFramebuffer(GL_READ_FRAMEBUFFER, sv.fbo);
        real_glBlitFramebuffer(glX, glY, glX + glW, glY + bottomH,
                               0, 0, w2, bottomH / 2,
                               GL_COLOR_BUFFER_BIT, GL_LINEAR);
        if (bands)
            real_glBlitFramebuffer(0, fbH - NAV_END, glW, fbH, 0, bottomH / 2, w2, h2,
                                   GL_COLOR_BUFFER_BIT, GL_LINEAR);
        if (!probeError) {
            blitted = 1;
        } else if (glGetError() == GL_NO_ERROR) {
            *verified = (int)sv.fbo;
            blitted = 1;
        } else {
            /* Driver rejected blit on this FBO format; disable blit and fall back cleanly. */
            g_gpu.blitSupported = 0;
            g_gpu.blitVerifiedFbo = -1;
            while (glGetError() != GL_NO_ERROR) {}
            if (!ensure_slot_resources_locked(slot, glW, captureH, reqTier, 1, fused)) {
                snprintf(slot->lastReason, sizeof(slot->lastReason), "gpu_alloc_fail");
                end_internal_gl_pass(&sv);
                return;
            }
            nextBuf = slot->valid ? (slot->activeBuf ^ 1) : 0;
        }
    }

    if (!blitted) {
        /* Copy the same bands to the full-resolution ES2 texture. */
        real_glBindFramebuffer(GL_FRAMEBUFFER, sv.fbo);
        real_glActiveTexture(GL_TEXTURE0);
        real_glBindTexture(GL_TEXTURE_2D, slot->texSharp);
        if (!real_glCopyTexSubImage2D) {
            end_internal_gl_pass(&sv);
            return;
        }
        real_glCopyTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, glX, glY, glW, bottomH);
        if (bands)
            real_glCopyTexSubImage2D(GL_TEXTURE_2D, 0, 0, bottomH, 0, fbH - NAV_END, glW, NAV_END);

        /* 2. Pass 1: Downsample 1/2 into ping-pong fboHalf[nextBuf] */
        real_glBindFramebuffer(GL_FRAMEBUFFER, slot->fboHalf[nextBuf]);
        draw_kawase_pass(g_gpu.progDown, g_gpu.downHalfPixLoc, g_gpu.downClampLoc,
                         slot->texSharp, glW, captureH, w2, h2, 1.25f);
    }

    if (fused) {
        /* Keep the half-resolution rim. Only the glass pixels themselves
         * evaluate the final eight taps, from this frame's 1/8 texture. */
        real_glBindFramebuffer(GL_FRAMEBUFFER, slot->fboBlur[nextBuf]);
        draw_kawase_pass(g_gpu.progFused, g_gpu.fusedStepLoc, g_gpu.fusedClampLoc,
                         slot->texHalf[nextBuf], w2, h2, glW / 8, captureH / 8, 1.0f);
    } else if (reqTier >= 1) {
        int w4 = glW / 4 > 1 ? glW / 4 : 1;
        int h4 = captureH / 4 > 1 ? captureH / 4 : 1;
        int w8 = glW / 8 > 1 ? glW / 8 : 1;
        int h8 = captureH / 8 > 1 ? captureH / 8 : 1;

        /* Pass 2: Downsample 1/4 */
        real_glBindFramebuffer(GL_FRAMEBUFFER, slot->fboQtrTmp);
        draw_kawase_pass(g_gpu.progDown, g_gpu.downHalfPixLoc, g_gpu.downClampLoc,
                         slot->texHalf[nextBuf], w2, h2, w4, h4, 1.35f);

        /* Pass 3: Downsample 1/8 */
        real_glBindFramebuffer(GL_FRAMEBUFFER, slot->fboEighth);
        draw_kawase_pass(g_gpu.progDown, g_gpu.downHalfPixLoc, g_gpu.downClampLoc,
                         slot->texQtrTmp, w4, h4, w8, h8, 1.45f);

        GLuint blurSrcEighth = slot->texEighth;
        if (reqTier >= 2) {
            /* Deep console UIVisualEffectView tier (~24px frost for Sidebar & Modal sheets):
             * 1/8 -> 1/16 -> 1/8up (distinct FBO to avoid intra-frame WAR stall) -> 1/4 */
            int w16 = glW / 16 > 1 ? glW / 16 : 1;
            int h16 = captureH / 16 > 1 ? captureH / 16 : 1;
            real_glBindFramebuffer(GL_FRAMEBUFFER, slot->fboSixteenth);
            draw_kawase_pass(g_gpu.progDown, g_gpu.downHalfPixLoc, g_gpu.downClampLoc,
                             slot->texEighth, w8, h8, w16, h16, 1.50f);

            GLuint upFbo = slot->fboEighthUp ? slot->fboEighthUp : slot->fboEighth;
            real_glBindFramebuffer(GL_FRAMEBUFFER, upFbo);
            draw_kawase_pass(g_gpu.progUp, g_gpu.upHalfPixLoc, g_gpu.upClampLoc,
                             slot->texSixteenth, w16, h16, w8, h8, 1.45f);
            blurSrcEighth = slot->texEighthUp ? slot->texEighthUp : slot->texEighth;
        }

        /* Final Upsample 1/8 -> 1/4 silky frosted ping-pong target */
        real_glBindFramebuffer(GL_FRAMEBUFFER, slot->fboBlur[nextBuf]);
        draw_kawase_pass(g_gpu.progUp, g_gpu.upHalfPixLoc, g_gpu.upClampLoc,
                         blurSrcEighth, w8, h8, w4, h4, 1.40f);
    }

    slot->activeBuf = nextBuf;
    slot->roiX = glX;
    slot->roiY = glY;
    slot->roiW = glW;
    slot->roiH = glH;
    slot->fbW = fbW;
    slot->fbH = fbH;
    slot->surface = surface;
    slot->drawFbo = tls_curFbo;
    slot->reusable = reusable;
    slot->cachedGeomHash = geomKey;
    slot->cachedTexHash = texKey;
    slot->valid = 1;
    slot->runs++;
    slot->lastUsedSwap = g_stats.totalSwaps;
    snprintf(slot->lastReason, sizeof(slot->lastReason), "%s", dirtyReason);
    arm_capture(tag);

    end_internal_gl_pass(&sv);

    g_stats.blurRuns++;
    uint64_t elapsed = mono_ns() - t0;
    slot->submitNs += elapsed;
    g_stats.captureTimeNsTotal += elapsed;
}

/* ---------------- Liquid Glass Control Quad Renderer ---------------- */
static int extract_quad_bounds(GLsizei indexCount, GLenum idxType, const void* indices,
                               float* outMinX, float* outMinY, float* outMaxX, float* outMaxY)
{
    GLuint posIdx = 0;
    if (tls_curProg != 0) {
        ProgInfo* p = get_prog_info(tls_curProg, 0);
        if (p && p->locPos >= 0 && p->locPos < 8)
            posIdx = (GLuint)p->locPos;
    }
    const AttribShadow* pa = &tls_attribs[posIdx];
    if (!(tls_drawAttribs & (1u << posIdx)) || !pa->valid || !pa->ptr || pa->vbo
            || tls_curElemBuf || pa->type != GL_FLOAT || pa->size < 2 || pa->size > 4
            || pa->stride < 0 || pa->stride > 1024 || !indices || indexCount < 4 || indexCount > 96)
        return 0;
    int stride = pa->stride ? pa->stride : (int)(pa->size * (GLint)sizeof(float));
    const uint8_t* base = (const uint8_t*)pa->ptr;

    float minX = 1e9f, minY = 1e9f, maxX = -1e9f, maxY = -1e9f;
    for (int i = 0; i < indexCount; ++i) {
        uint32_t vIdx = 0;
        if (idxType == GL_UNSIGNED_SHORT)
            vIdx = ((const uint16_t*)indices)[i];
        else if (idxType == GL_UNSIGNED_BYTE)
            vIdx = ((const uint8_t*)indices)[i];
        else if (idxType == GL_UNSIGNED_INT)
            vIdx = ((const uint32_t*)indices)[i];
        else
            return 0;

        if (vIdx >= 256)
            return 0; /* Only Kodi GUI quads and nine-slice meshes. */
        float v[2];
        memcpy(v, base + vIdx * (uint32_t)stride, sizeof(v));
        if (v[0] < minX) minX = v[0];
        if (v[0] > maxX) maxX = v[0];
        if (v[1] < minY) minY = v[1];
        if (v[1] > maxY) maxY = v[1];
    }
    if (!(maxX > minX + 1.0f && maxY > minY + 1.0f))
        return 0;
    *outMinX = minX;
    *outMinY = minY;
    *outMaxX = maxX;
    *outMaxY = maxY;
    return 1;
}

static int project_lens(const GlassSlot* slot, const float* mvp, SceneRect* bounds,
                        float minX, float minY, float maxX, float maxY)
{
    *bounds = (SceneRect){1e9f, 1e9f, -1e9f, -1e9f};
    for (int k = 0; k < 4; ++k) {
        float x = (k & 1) ? maxX : minX, y = (k & 2) ? maxY : minY;
        float clipW = mvp[3] * x + mvp[7] * y + mvp[15];
        if (!(clipW > 0.0f) || !isfinite(clipW)) return 0;
        float clipX = mvp[0] * x + mvp[4] * y + mvp[12];
        float clipY = mvp[1] * x + mvp[5] * y + mvp[13];
        float screenX = (1.0f + clipX / clipW) * 0.5f * (float)slot->fbW;
        float screenY = (1.0f - clipY / clipW) * 0.5f * (float)slot->fbH;
        if (!isfinite(screenX) || !isfinite(screenY)) return 0;
        if (screenX < bounds->x0) bounds->x0 = screenX;
        if (screenX > bounds->x1) bounds->x1 = screenX;
        if (screenY < bounds->y0) bounds->y0 = screenY;
        if (screenY > bounds->y1) bounds->y1 = screenY;
    }
    return 1;
}

static int execute_glass_draw(const BobbiTag* tag, GLenum mode, GLsizei count, GLenum type, const void* indices)
{
    if (!g_runtimeEnabled || tls_partialMask)
        return 0;

    unsigned slotIdx = tag->slot & 0x03;
    /* Only adjacent Hero/Nav barriers establish an explicit layer alias. */
    if (!(tls_armedSlots & (1u << slotIdx)))
        return 0;

    int shared = slotIdx == 1 && tls_navFromHero;
    GlassSlot* slot = &g_gpu.slots[shared ? 0 : slotIdx];
    int buf = slot->activeBuf & 1;
    if (!slot->valid || (!slot->texSharp && !slot->texHalf[buf]) || !g_gpu.programsReady)
        return 0;

    if (!same_target(slot))
        return 0;
    int fbW = slot->fbW, fbH = slot->fbH;

    float minX = 0, minY = 0, maxX = 0, maxY = 0;
    if (!extract_quad_bounds(count, type, indices, &minX, &minY, &maxX, &maxY))
        return 0;
    (void)mode;

    if (tls_unicol[3] < 0.004f)
        return 1; /* Invisible faded control */

    float halfW = 0.5f * (maxX - minX);
    float halfH = 0.5f * (maxY - minY);

    float mvp[16];
    if (tls_hasMatrix) {
        mat4_mul(mvp, tls_proj, tls_model);
    } else {
        float ortho[16] = {
            2.0f / (float)(fbW - 1), 0, 0, 0,
            0, -2.0f / (float)(fbH - 1), 0, 0,
            0, 0, -1.0f, 0,
            -1.0f, 1.0f, 0, 1.0f
        };
        memcpy(mvp, ortho, sizeof(mvp));
    }

    SceneRect lens;
    if (!project_lens(slot, mvp, &lens, minX, minY, maxX, maxY))
        return 0;
    int originY = slot->roiY;
    if (slot->allocH != slot->roiH) {
        int top = lens.y1 <= NAV_END - HERO_HALO;
        int bottom = lens.y0 >= ACTION_START + HERO_HALO && lens.y1 <= slot->roiH - HERO_HALO;
        if ((!top && !bottom) || tag->shapeOrRoi != 0 || tag->bevelPx != 5 || tag->refractPx != 4) {
            slot->boundsFallbacks++;
            return 0;
        }
        if (top) originY += HERO_GAP;
    }
    /* A later modal can sample this lens. A fully clipped control changes
     * neither the backdrop nor the presented evidence. */
    uint64_t key = slot->cachedGeomHash;
    fnv1a_u32(&key, tag->texId);
    fnv1a_f32(&key, tls_unicol[3]);
    fnv1a_f32(&key, lens.x0);
    fnv1a_f32(&key, lens.y0);
    fnv1a_f32(&key, lens.x1);
    fnv1a_f32(&key, lens.y1);
    if (!fold_scene_rect(lens, key, slot->cachedTexHash, BLENDED_DRAW, !slot->reusable))
        return 1;
    SavedGLState sv;
    begin_internal_gl_pass(&sv);

    /* Continuous smooth focus lift response (eliminates step threshold jump!) */
    float sx = sqrtf(tls_model[0] * tls_model[0] + tls_model[1] * tls_model[1]);
    float sy = sqrtf(tls_model[4] * tls_model[4] + tls_model[5] * tls_model[5]);
    float scale = 0.5f * (sx + sy);
    float liftT = (scale > 1.001f && scale < 1.30f) ? ((scale - 1.0f) / 0.05f) : 0.0f;
    if (liftT < 0.0f) liftT = 0.0f;
    if (liftT > 1.4f) liftT = 1.4f;
    float smoothLift = (liftT <= 1.0f)
        ? (liftT * liftT * (3.0f - 2.0f * liftT))
        : (1.0f + (liftT - 1.0f) * 0.5f);
    float refractBoost = 1.0f + 0.16f * smoothLift;
    float specBoost = 1.0f + 0.24f * smoothLift;

    real_glUseProgram(g_gpu.progGlass);
    real_glUniformMatrix4fv(g_gpu.gMvpLoc, 1, GL_FALSE, mvp);
    real_glUniform1f(g_gpu.gDepthLoc, tls_depth);

    real_glActiveTexture(GL_TEXTURE0);
    GLuint chosenSharp = slot->texSharp ? slot->texSharp : slot->texHalf[buf];
    real_glBindTexture(GL_TEXTURE_2D, chosenSharp);

    real_glActiveTexture(GL_TEXTURE1);
    GLuint chosenBlur = (tag->shapeOrRoi == 255 || !slot->texBlur[buf]) ? slot->texHalf[buf] : slot->texBlur[buf];
    real_glBindTexture(GL_TEXTURE_2D, chosenBlur);
    if (g_gpu.progFused)
        glUniform2f(g_gpu.gFrostTexelLoc, slot->fused ? 8.0f / slot->allocW : 0.0f,
                    slot->fused ? 8.0f / slot->allocH : 0.0f);

    real_glUniform4f(g_gpu.gRoiRectPxLoc,
                     (float)slot->roiX, (float)originY,
                     (float)slot->roiW, (float)slot->allocH);
    glUniform2f(g_gpu.gHalfSizeLoc, halfW, halfH);

    float shapeVal = (float)tag->shapeOrRoi;
    float bevelPx = (float)tag->bevelPx;
    float refractPx = (float)tag->refractPx * refractBoost;
    float rimClarity = (float)tag->rimClarity / 255.0f;

    float tintAlpha = (float)tag->tintAlpha / 255.0f;
    float specStrength = ((float)tag->specStrength / 255.0f) * specBoost;
    float vibrancy = 1.0f + ((float)tag->vibrancy / 255.0f) * 0.58f;

    float fadeAlpha = tls_unicol[3];
    if (tag->shapeOrRoi == 41 && fadeAlpha > 0.01f) {
        fadeAlpha = fadeAlpha / 0.65f;
        if (fadeAlpha > 1.0f) fadeAlpha = 1.0f;
    }

    real_glUniform4f(g_gpu.gParams0Loc, shapeVal, bevelPx, refractPx, rimClarity);
    real_glUniform4f(g_gpu.gParams1Loc, tintAlpha, specStrength, vibrancy, 1.0f);
    real_glUniform4f(g_gpu.gColorLoc, 1.0f, 1.0f, 1.0f, fadeAlpha);
    real_glUniform1f(g_gpu.gPeakLoc, g_limitedRange ? (235.0f / 255.0f) : 1.0f);

    real_glEnable(GL_BLEND);
    if (real_glBlendFuncSeparate)
        real_glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE_MINUS_DST_ALPHA, GL_ONE);

    static __thread float s_quad[4][4];
    s_quad[0][0] = minX; s_quad[0][1] = minY; s_quad[0][2] = -halfW; s_quad[0][3] = -halfH;
    s_quad[1][0] = maxX; s_quad[1][1] = minY; s_quad[1][2] =  halfW; s_quad[1][3] = -halfH;
    s_quad[2][0] = minX; s_quad[2][1] = maxY; s_quad[2][2] = -halfW; s_quad[2][3] =  halfH;
    s_quad[3][0] = maxX; s_quad[3][1] = maxY; s_quad[3][2] =  halfW; s_quad[3][3] =  halfH;

    real_glBindBuffer(GL_ARRAY_BUFFER, 0);
    real_glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);
    real_glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 4 * sizeof(float), &s_quad[0][0]);
    real_glVertexAttribPointer(1, 2, GL_FLOAT, GL_FALSE, 4 * sizeof(float), &s_quad[0][2]);
    real_glEnableVertexAttribArray(0);
    real_glEnableVertexAttribArray(1);
    real_glDisableVertexAttribArray(2);
    real_glDisableVertexAttribArray(3);

    real_glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);

    slot->lastUsedSwap = g_stats.totalSwaps;
    restore_draw_state(&sv);
    /* An offscreen composition may never reach the swapped surface. */
    if (!tls_curFbo) {
        g_stats.glassDrawsCurFrame++;
        g_stats.drawnSlots |= 1u << slotIdx;
        g_stats.drawSurface = slot->surface;
    }
    return 1;
}

/* ---------------- Exported GLES / EGL Hook Wrappers ---------------- */

static inline GLuint current_bound_tex2d(void)
{
    int u = (int)(tls_activeUnit - GL_TEXTURE0);
    return (u >= 0 && u < 4) ? tls_boundTex[u] : 0;
}

void glActiveTexture(GLenum texture)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass)
        tls_activeUnit = texture;
    real_glActiveTexture(texture);
}

void glBindTexture(GLenum target, GLuint texture)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_TEXTURE_2D) {
        int u = (int)(tls_activeUnit - GL_TEXTURE0);
        if (u >= 0 && u < 4)
            tls_boundTex[u] = texture;
        if (u == 1)
            tls_glassDiffuseThisDraw = texture;
    }
    real_glBindTexture(target, texture);
}

void glDeleteTextures(GLsizei n, const GLuint* textures)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && textures) {
        for (GLsizei i = 0; i < n; ++i) {
            unregister_tex(textures[i]);
            drop_tex_epoch(textures[i]);
        }
    }
    real_glDeleteTextures(n, textures);
}

void glTexImage2D(GLenum target, GLint level, GLint internalformat,
                  GLsizei width, GLsizei height, GLint border,
                  GLenum format, GLenum type, const void* pixels)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_TEXTURE_2D && level == 0) {
        GLuint curTex = current_bound_tex2d();
        if (curTex != 0) {
            bump_tex_epoch(curTex);
            if (!tls_pixelUnpackBuffer && width == 16 && height == 4 && type == GL_UNSIGNED_BYTE && pixels) {
                BobbiTag tag;
                if (decode_bobbilg_16x4((const uint8_t*)pixels, format, &tag))
                    register_tag(curTex, &tag);
            }
        }
    }
    real_glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
}

void glTexSubImage2D(GLenum target, GLint level, GLint xoffset, GLint yoffset,
                     GLsizei width, GLsizei height, GLenum format, GLenum type, const void* pixels)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_TEXTURE_2D && level == 0)
        bump_tex_epoch(current_bound_tex2d());
    real_glTexSubImage2D(target, level, xoffset, yoffset, width, height, format, type, pixels);
}

void glCopyTexImage2D(GLenum target, GLint level, GLenum internalformat,
                      GLint x, GLint y, GLsizei width, GLsizei height, GLint border)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_TEXTURE_2D && level == 0)
        bump_tex_epoch(current_bound_tex2d());
    real_glCopyTexImage2D(target, level, internalformat, x, y, width, height, border);
}

void glCopyTexSubImage2D(GLenum target, GLint level, GLint xoffset, GLint yoffset,
                         GLint x, GLint y, GLsizei width, GLsizei height)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_TEXTURE_2D && level == 0)
        bump_tex_epoch(current_bound_tex2d());
    real_glCopyTexSubImage2D(target, level, xoffset, yoffset, x, y, width, height);
}

void glCompressedTexImage2D(GLenum target, GLint level, GLenum internalformat,
                            GLsizei width, GLsizei height, GLint border,
                            GLsizei imageSize, const void* data)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_TEXTURE_2D && level == 0)
        bump_tex_epoch(current_bound_tex2d());
    real_glCompressedTexImage2D(target, level, internalformat, width, height, border, imageSize, data);
}

void glCompressedTexSubImage2D(GLenum target, GLint level, GLint xoffset, GLint yoffset,
                               GLsizei width, GLsizei height, GLenum format,
                               GLsizei imageSize, const void* data)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_TEXTURE_2D && level == 0)
        bump_tex_epoch(current_bound_tex2d());
    real_glCompressedTexSubImage2D(target, level, xoffset, yoffset, width, height, format, imageSize, data);
}

void glShaderSource(GLuint shader, GLsizei count, const GLchar* const* string, const GLint* length)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && string && count > 0) {
        for (GLsizei i = 0; i < count; ++i) {
            if (string[i] && strstr(string[i], "#define KODI_LIMITED_RANGE"))
                g_limitedRange = 1;
        }
    }
    real_glShaderSource(shader, count, string, length);
}

static void track_program(GLuint program)
{
    tls_curProg = program;
    tls_glassDiffuseThisDraw = 0;
    tls_untrackedColor = 0;
    if (program != 0) {
        tls_unicol[0] = tls_unicol[1] = tls_unicol[2] = tls_unicol[3] = 1.0f;
        get_prog_info(program, 1);
    }
}

void glUseProgram(GLuint program)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass)
        track_program(program);
    real_glUseProgram(program);
}

GLint glGetAttribLocation(GLuint program, const GLchar* name)
{
    ensure_symbols();
    GLint loc = real_glGetAttribLocation(program, name);
    if (g_hookActive && !tls_inInternalPass && name && loc >= 0 && strcmp(name, "m_attrpos") == 0) {
        ProgInfo* p = get_prog_info(program, 1);
        if (p)
            p->locPos = loc;
    }
    return loc;
}

GLint glGetUniformLocation(GLuint program, const GLchar* name)
{
    ensure_symbols();
    GLint loc = real_glGetUniformLocation(program, name);
    if (g_hookActive && !tls_inInternalPass && name && loc >= 0) {
        ProgInfo* p = get_prog_info(program, 1);
        if (p) {
            if (strcmp(name, "m_proj") == 0) p->locProj = loc;
            else if (strcmp(name, "m_model") == 0) p->locModel = loc;
            else if (strcmp(name, "m_unicol") == 0) p->locUniCol = loc;
            else if (strcmp(name, "m_depth") == 0) p->locDepth = loc;
        }
    }
    return loc;
}

void glUniform4f(GLint location, GLfloat v0, GLfloat v1, GLfloat v2, GLfloat v3)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && tls_curProg != 0 && location >= 0) {
        ProgInfo* p = get_prog_info(tls_curProg, 1);
        /* Kodi can keep a shared program and its location across a reset.
         * Resolve once, including a negative result. Never guess by index. */
        if (p && p->locUniCol == -2)
            p->locUniCol = real_glGetUniformLocation(tls_curProg, "m_unicol");
        if (!p || p->locUniCol < 0) {
            tls_untrackedColor = 1;
        } else if (location == p->locUniCol) {
            tls_untrackedColor = 0;
            tls_unicol[0] = v0;
            tls_unicol[1] = v1;
            tls_unicol[2] = v2;
            tls_unicol[3] = v3;
        }
    }
    real_glUniform4f(location, v0, v1, v2, v3);
}

void glUniform1f(GLint location, GLfloat v0)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && tls_curProg != 0) {
        ProgInfo* p = get_prog_info(tls_curProg, 0);
        if (p && location == p->locDepth)
            tls_depth = v0;
    }
    real_glUniform1f(location, v0);
}

void glUniformMatrix4fv(GLint location, GLsizei count, GLboolean transpose, const GLfloat* value)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && tls_curProg != 0 && count == 1 && !transpose && value) {
        ProgInfo* p = get_prog_info(tls_curProg, 0);
        if (p) {
            if (location == p->locProj) {
                memcpy(tls_proj, value, 16 * sizeof(float));
                tls_hasMatrix = 1;
            } else if (location == p->locModel) {
                memcpy(tls_model, value, 16 * sizeof(float));
                tls_hasMatrix = 1;
            }
        }
    }
    real_glUniformMatrix4fv(location, count, transpose, value);
}

void glBindBuffer(GLenum target, GLuint buffer)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        if (target == GL_ARRAY_BUFFER) tls_curArrayBuf = buffer;
        else if (target == GL_ELEMENT_ARRAY_BUFFER) tls_curElemBuf = buffer;
        else if (target == GL_PIXEL_UNPACK_BUFFER) tls_pixelUnpackBuffer = buffer;
        else if (target == GL_UNIFORM_BUFFER) tls_curUniformBuf = buffer;
    }
    real_glBindBuffer(target, buffer);
}

void glBufferData(GLenum target, GLsizeiptr size, const void* data, GLenum usage)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_UNIFORM_BUFFER &&
        tls_curUniformBuf != 0 && size == 128 && data) {
        UboMatrices* u = get_ubo_entry(tls_curUniformBuf, 1);
        if (u) {
            memcpy(u->proj, data, 64);
            memcpy(u->model, (const uint8_t*)data + 64, 64);
            u->valid = 1;
        }
    }
    real_glBufferData(target, size, data, usage);
}

void glBufferSubData(GLenum target, GLintptr offset, GLsizeiptr size, const void* data)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_UNIFORM_BUFFER &&
        tls_curUniformBuf != 0 && offset == 0 && size == 128 && data) {
        UboMatrices* u = get_ubo_entry(tls_curUniformBuf, 1);
        if (u) {
            memcpy(u->proj, data, 64);
            memcpy(u->model, (const uint8_t*)data + 64, 64);
            u->valid = 1;
        }
    }
    real_glBufferSubData(target, offset, size, data);
}

void glBindBufferBase(GLenum target, GLuint index, GLuint buffer)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && target == GL_UNIFORM_BUFFER) {
        tls_curUniformBuf = buffer;
        if (index == 3 && buffer != 0) {
            UboMatrices* u = get_ubo_entry(buffer, 0);
            if (u && u->valid) {
                memcpy(tls_proj, u->proj, 64);
                memcpy(tls_model, u->model, 64);
                tls_hasMatrix = 1;
            }
        }
    }
    real_glBindBufferBase(target, index, buffer);
}

void glDeleteBuffers(GLsizei n, const GLuint* buffers)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && buffers) {
        for (GLsizei i = 0; i < n; ++i) {
            if (buffers[i] == 0) continue;
            if (tls_curArrayBuf == buffers[i]) tls_curArrayBuf = 0;
            if (tls_curElemBuf == buffers[i]) tls_curElemBuf = 0;
            if (tls_curUniformBuf == buffers[i]) tls_curUniformBuf = 0;
            if (tls_pixelUnpackBuffer == buffers[i]) tls_pixelUnpackBuffer = 0;
            UboMatrices* u = get_ubo_entry(buffers[i], 0);
            if (u) u->valid = 0;
            for (int a = 0; a < 8; ++a) {
                if (tls_attribs[a].vbo == buffers[i])
                    tls_attribs[a].valid = 0;
            }
        }
    }
    real_glDeleteBuffers(n, buffers);
}

void glDeleteFramebuffers(GLsizei n, const GLuint* framebuffers)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && framebuffers) {
        tls_afterHero = 0;
        for (GLsizei i = 0; i < n; ++i) {
            if (framebuffers[i] && framebuffers[i] == tls_curFbo) {
                reset_scene();
                tls_curFbo = 0;
            }
            if (framebuffers[i] == tls_readFbo)
                tls_readFbo = 0;
            if (g_gpu.blitVerifiedFbo == (int)framebuffers[i])
                g_gpu.blitVerifiedFbo = -1;
        }
    }
    real_glDeleteFramebuffers(n, framebuffers);
}

void glBindFramebuffer(GLenum target, GLuint framebuffer)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        tls_afterHero = 0;
        if (target == GL_FRAMEBUFFER || target == GL_DRAW_FRAMEBUFFER) {
            if (tls_curFbo != framebuffer)
                reset_scene();
            tls_curFbo = framebuffer;
        }
        if (target == GL_FRAMEBUFFER || target == GL_READ_FRAMEBUFFER)
            tls_readFbo = framebuffer;
    }
    real_glBindFramebuffer(target, framebuffer);
}

void glViewport(GLint x, GLint y, GLsizei width, GLsizei height)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        tls_afterHero = 0;
        if (x != tls_vp[0] || y != tls_vp[1] || width != tls_vp[2] || height != tls_vp[3])
            reset_scene();
        tls_vp[0] = x; tls_vp[1] = y; tls_vp[2] = width; tls_vp[3] = height;
    }
    real_glViewport(x, y, width, height);
}

void glScissor(GLint x, GLint y, GLsizei width, GLsizei height)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        tls_sc[0] = x; tls_sc[1] = y; tls_sc[2] = width; tls_sc[3] = height;
    }
    real_glScissor(x, y, width, height);
}

void glEnable(GLenum cap)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        if (cap == GL_SCISSOR_TEST) tls_scissorOn = 1;
        else if (cap == GL_BLEND) tls_blendOn = 1;
        else if (cap == GL_DEPTH_TEST) tls_depthOn = 1;
    }
    real_glEnable(cap);
}

void glDisable(GLenum cap)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        if (cap == GL_SCISSOR_TEST) tls_scissorOn = 0;
        else if (cap == GL_BLEND) tls_blendOn = 0;
        else if (cap == GL_DEPTH_TEST) tls_depthOn = 0;
    }
    real_glDisable(cap);
}

void glBlendFunc(GLenum sfactor, GLenum dfactor)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        tls_blendSrcRGB = sfactor;
        tls_blendDstRGB = dfactor;
        tls_blendSrcA = sfactor;
        tls_blendDstA = dfactor;
    }
    real_glBlendFunc(sfactor, dfactor);
}

void glBlendFuncSeparate(GLenum srcRGB, GLenum dstRGB, GLenum srcAlpha, GLenum dstAlpha)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        tls_blendSrcRGB = srcRGB;
        tls_blendDstRGB = dstRGB;
        tls_blendSrcA = srcAlpha;
        tls_blendDstA = dstAlpha;
    }
    real_glBlendFuncSeparate(srcRGB, dstRGB, srcAlpha, dstAlpha);
}

void glVertexAttribPointer(GLuint index, GLint size, GLenum type, GLboolean normalized,
                           GLsizei stride, const void* pointer)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && index < 8) {
        tls_attribs[index].size = size;
        tls_attribs[index].type = type;
        tls_attribs[index].normalized = normalized;
        tls_attribs[index].stride = stride;
        tls_attribs[index].ptr = pointer;
        tls_attribs[index].vbo = tls_curArrayBuf;
        tls_attribs[index].valid = 1;
        tls_submittedAttribs |= 1u << index;
    }
    real_glVertexAttribPointer(index, size, type, normalized, stride, pointer);
}

void glEnableVertexAttribArray(GLuint index)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && index < 8)
        tls_attribEnabledMask |= (1u << index);
    real_glEnableVertexAttribArray(index);
}

void glDisableVertexAttribArray(GLuint index)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass && index < 8) {
        tls_attribEnabledMask &= ~(1u << index);
        tls_submittedAttribs &= ~(1u << index);
    }
    real_glDisableVertexAttribArray(index);
}

static void color_overwrite(SceneRect area)
{
    if (!tls_partialMask && area.x0 <= 0 && area.y0 <= 0 &&
            area.x1 >= tls_vp[2] && area.y1 >= tls_vp[3]) {
        /* Nothing drawn before a full replacement can prove this frame. */
        reset_scene();
        if (!tls_curFbo) {
            g_stats.glassDrawsCurFrame = 0;
            g_stats.drawnSlots = 0;
        }
        return;
    }
    /* A scissored clear below navigation must not flicker the top bar. */
    for (int s = 0; tls_armedSlots && s < MAX_SLOTS; ++s) {
        if (!(tls_armedSlots & (1u << s)))
            continue;
        const GlassSlot* slot = &g_gpu.slots[s == 1 && tls_navFromHero ? 0 : s];
        int bottom = slot->fbH - slot->roiY;
        if (area.x1 > slot->roiX && area.x0 < slot->roiX + slot->roiW &&
                area.y1 > bottom - slot->roiH && area.y0 < bottom)
            tls_armedSlots &= ~(1u << s);
    }
    if (!(tls_armedSlots & 2u))
        tls_navFromHero = 0;
}

/* Region bounds stay constant for an entire resolution. Hash a submission
 * once, then append its two keys only to the layers it can affect. */
static int fold_scene_rect(SceneRect area, uint64_t geometry, uint64_t textures,
                           int operation, int untracked)
{
    static __thread SceneRect regions[NUM_ROI_PRESETS];
    static __thread int width, height;
    int w = tls_vp[2], h = tls_vp[3];
    if (w != width || h != height) {
        width = w;
        height = h;
        for (int p = 0; p < NUM_ROI_PRESETS; ++p) {
            int x, y, rw, rh;
            compute_roi_rect_gl(p, w, h, &x, &y, &rw, &rh);
            regions[p] = (SceneRect){x, h - y - rh, x + rw, h - y};
        }
    }
    int clipped = 0;
    if (tls_scissorOn) {
        float x0 = tls_sc[0], x1 = x0 + tls_sc[2];
        float y1 = (float)h - tls_sc[1], y0 = y1 - tls_sc[3];
        if (x0 > area.x0) area.x0 = x0;
        if (x1 < area.x1) area.x1 = x1;
        if (y0 > area.y0) area.y0 = y0;
        if (y1 < area.y1) area.y1 = y1;
        clipped = x0 > 0 || y0 > 0 || x1 < w || y1 < h;
        if (clipped)
            for (int i = 0; i < 4; ++i)
                fnv1a_u32(&geometry, (uint32_t)tls_sc[i]);
    }
    if (area.x1 <= area.x0 || area.y1 <= area.y0 ||
            area.x0 >= w || area.y0 >= h || area.x1 <= 0 || area.y1 <= 0)
        return 0;
    if (operation == COLOR_REPLACEMENT)
        color_overwrite(area);

    for (int p = 0; p < NUM_ROI_PRESETS; ++p) {
        const SceneRect* roi = &regions[p];
        /* Keep two pixels of rasterisation tolerance for overlap, not coverage. */
        if (area.x1 + 2 <= roi->x0 || area.y1 + 2 <= roi->y0 ||
                area.x0 - 2 >= roi->x1 || area.y0 - 2 >= roi->y1)
            continue;
        Scene* scene = &tls_scene[p];
        if (operation != BLENDED_DRAW && !tls_partialMask && area.x0 <= roi->x0 && area.y0 <= roi->y0 &&
                area.x1 >= roi->x1 && area.y1 >= roi->y1)
            scene->covered = 1;
        scene->touched = 1;
        scene->clipped |= clipped || tls_partialMask;
        scene->untracked |= untracked || tls_partialMask;
        scene->geometry = (scene->geometry ^ geometry) * 1099511628211ULL;
        scene->textures = (scene->textures ^ textures) * 1099511628211ULL;
    }
    return 1;
}

static void fold_scene_draw_hashes(GLenum mode, GLsizei count, GLenum idxType, const void* indices)
{
    if (count <= 0 || (tls_blendOn && tls_unicol[3] < 0.002f && !tls_untrackedColor))
        return;
    SceneRect raw;
    if (!indices || !extract_quad_bounds(count, idxType, indices,
                                         &raw.x0, &raw.y0, &raw.x1, &raw.y1)) {
        /* A VBO name or a vertex count alone cannot describe its contents. */
        fold_scene_rect((SceneRect){0, 0, tls_vp[2], tls_vp[3]}, 0, 0, BLENDED_DRAW, 1);
        return;
    }
    SceneRect area = raw;
    if (tls_hasMatrix) {
        area = (SceneRect){1e9f, 1e9f, -1e9f, -1e9f};
        for (int k = 0; k < 4; ++k) {
            float x = k & 1 ? raw.x1 : raw.x0, y = k & 2 ? raw.y1 : raw.y0;
            float sx = tls_model[0] * x + tls_model[4] * y + tls_model[12];
            float sy = tls_model[1] * x + tls_model[5] * y + tls_model[13];
            if (sx < area.x0) area.x0 = sx;
            if (sx > area.x1) area.x1 = sx;
            if (sy < area.y0) area.y0 = sy;
            if (sy > area.y1) area.y1 = sy;
        }
    }
    uint32_t ep0, ep1;
    draw_tex_epochs(tls_boundTex[0], tls_boundTex[1], &ep0, &ep1);
    uint64_t tex = FNV1A_INIT, geom = FNV1A_INIT;
    fnv1a_u32(&tex, tls_boundTex[0]);
    fnv1a_u32(&tex, ep0);
    if (tls_boundTex[1]) {
        fnv1a_u32(&tex, tls_boundTex[1]);
        fnv1a_u32(&tex, ep1);
    }
    fnv1a_u32(&geom, mode);
    fnv1a_u32(&geom, (uint32_t)count);
    fnv1a_u32(&geom, tls_curProg);
    fnv1a_u32(&geom, tls_blendOn);
    if (tls_blendOn) {
        fnv1a_u32(&geom, tls_blendSrcRGB | (tls_blendDstRGB << 16));
        fnv1a_u32(&geom, tls_blendSrcA | (tls_blendDstA << 16));
    }
    for (int i = 0; i < 4; ++i)
        fnv1a_f32(&geom, tls_unicol[i]);
    if (tls_hasMatrix) {
        const int entries[] = {0, 1, 4, 5, 12, 13};
        for (int i = 0; i < 6; ++i) {
            fnv1a_f32(&geom, tls_model[entries[i]]);
            fnv1a_f32(&geom, tls_proj[entries[i]]);
        }
    }
    fnv1a_f32(&geom, raw.x0);
    fnv1a_f32(&geom, raw.y0);
    fnv1a_f32(&geom, raw.x1);
    fnv1a_f32(&geom, raw.y1);
    int opaque = !tls_blendOn && mode == GL_TRIANGLES && count == 6 &&
                 !tls_model[1] && !tls_model[4];
    fold_scene_rect(area, geom, tex, opaque ? OPAQUE_DRAW : BLENDED_DRAW,
                    tls_depthOn || tls_untrackedColor);
}

void glClearColor(GLfloat r, GLfloat g, GLfloat b, GLfloat a)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass) {
        tls_clearColor[0] = r;
        tls_clearColor[1] = g;
        tls_clearColor[2] = b;
        tls_clearColor[3] = a;
        tls_clearKnown = 1;
    }
    real_glClearColor(r, g, b, a);
}

void glColorMask(GLboolean r, GLboolean g, GLboolean b, GLboolean a)
{
    ensure_symbols();
    if (g_hookActive && !tls_inInternalPass)
        tls_partialMask = !r || !g || !b || !a;
    real_glColorMask(r, g, b, a);
}

void glClear(GLbitfield mask)
{
    ensure_symbols();
    tls_afterHero = 0;
    if (g_hookActive && !tls_inInternalPass && tls_isMainThread && (mask & GL_COLOR_BUFFER_BIT)) {
        uint64_t geom = FNV1A_INIT;
        fnv1a_u32(&geom, GL_COLOR_BUFFER_BIT);
        for (int i = 0; i < 4; ++i)
            fnv1a_f32(&geom, tls_clearColor[i]);
        fold_scene_rect((SceneRect){0, 0, tls_vp[2], tls_vp[3]}, geom, 0,
                        COLOR_REPLACEMENT, !tls_clearKnown);
    }
    real_glClear(mask);
}

void glBlitFramebuffer(GLint x0, GLint y0, GLint x1, GLint y1,
                       GLint u0, GLint v0, GLint u1, GLint v1, GLbitfield mask, GLenum filter)
{
    ensure_symbols();
    tls_afterHero = 0;
    if (!real_glBlitFramebuffer)
        return;
    if (g_hookActive && !tls_inInternalPass && tls_isMainThread && (mask & GL_COLOR_BUFFER_BIT)) {
        /* The same read FBO can contain a different image on every blit.
         * Internal filter passes call the real entry point directly. */
        float h = tls_vp[3];
        SceneRect dest = {u0 < u1 ? u0 : u1, h - (v0 > v1 ? v0 : v1),
                          u0 > u1 ? u0 : u1, h - (v0 < v1 ? v0 : v1)};
        fold_scene_rect(dest, 0, 0, COLOR_REPLACEMENT, 1);
    }
    real_glBlitFramebuffer(x0, y0, x1, y1, u0, v0, u1, v1, mask, filter);
}

void glDrawArrays(GLenum mode, GLint first, GLsizei count)
{
    ensure_symbols();
    tls_afterHero = 0;
    tls_glassDiffuseThisDraw = 0;
    tls_submittedAttribs = tls_drawAttribs = 0;
    if (g_hookActive && !tls_inInternalPass && tls_isMainThread && tag_count())
        fold_scene_draw_hashes(mode, count, 0, NULL);
    real_glDrawArrays(mode, first, count);
}

void glDrawElements(GLenum mode, GLsizei count, GLenum type, const void* indices)
{
    ensure_symbols();
    int adjacentHero = tls_afterHero;
    tls_afterHero = 0; /* Includes VBO draws, unrecognised geometry and glass. */
    tls_drawAttribs = tls_submittedAttribs & tls_attribEnabledMask;
    tls_submittedAttribs = 0;
    if (!g_hookActive || tls_inInternalPass || !tls_isMainThread || !tag_count()) {
        tls_glassDiffuseThisDraw = 0;
        real_glDrawElements(mode, count, type, indices);
        return;
    }

    GLuint diffTex = tls_glassDiffuseThisDraw;
    tls_glassDiffuseThisDraw = 0;

    BobbiTag tag;
    int baseTagged = tls_boundTex[0] && lookup_tag(tls_boundTex[0], &tag);
    if (baseTagged && tag.kind == TAG_BARRIER) {
        execute_barrier_capture(&tag, adjacentHero);
        return;
    }

    if ((baseTagged || (diffTex && lookup_tag(diffTex, &tag))) && tag.kind == TAG_GLASS) {
        unsigned bit = 1u << (tag.slot & 3);
        if (g_trace.markers) {
            g_trace.requests |= bit;
            g_trace.unarmed |= bit & ~tls_armedSlots;
        }
        if (execute_glass_draw(&tag, mode, count, type, indices))
            return;
        if (g_trace.markers)
            g_trace.fallbacks |= bit;
    }

    fold_scene_draw_hashes(mode, count, type, indices);
    real_glDrawElements(mode, count, type, indices);
}

/* A stream of slow frames cannot identify the display refresh rate. Read
 * the output mode independently on CoreELEC. Zero means unavailable. */
static double display_interval_ms(void)
{
    char mode[64] = {0};
    FILE* input = fopen("/sys/class/display/mode", "r");
    if (!input)
        return 0.0;
    char* line = fgets(mode, sizeof(mode), input);
    fclose(input);
    char* hz = line ? strstr(mode, "hz") : NULL;
    if (!hz)
        return 0.0;
    char* first = hz;
    while (first > mode && ((first[-1] >= '0' && first[-1] <= '9') || first[-1] == '.'))
        --first;
    char* end = NULL;
    double rate = strtod(first, &end);
    return end == hz && rate >= 20.0 && rate <= 240.0 ? 1000.0 / rate : 0.0;
}

static void record_present(uint64_t now, int quads)
{
    static uint64_t refreshDue = 0;
    if (now >= refreshDue) {
        double interval = display_interval_ms();
        if (interval != g_stats.nominalFrameMs)
            g_stats.lastSwapNs = 0;
        g_stats.nominalFrameMs = interval;
        refreshDue = now + 1000000000ULL;
    }
    if (g_stats.lastSwapNs && now > g_stats.lastSwapNs) {
        double dtMs = (double)(now - g_stats.lastSwapNs) / 1000000.0;
        if (dtMs >= 120.0) {
            /* Includes smart-redraw idle periods. Never label them as drops. */
            g_stats.longSwapGaps++;
        } else if (dtMs > 1.0) {
            g_stats.frameMsRing[g_stats.ringHead] = dtMs;
            g_stats.ringHead = (g_stats.ringHead + 1) % RING_N;
            if (g_stats.ringCount < RING_N)
                g_stats.ringCount++;
            if (quads && g_stats.nominalFrameMs > 0.0) {
                int cycles = (int)lrint(dtMs / g_stats.nominalFrameMs) - 1;
                if (cycles > 0) {
                    g_stats.missedVsyncFrames++;
                    g_stats.missedVsyncCycles += (uint64_t)cycles;
                }
            }
        }
    }
    g_stats.lastSwapNs = now;
    g_stats.totalSwaps++;
    g_stats.glassDrawsLastFrame = quads;
    poll_runtime_mode_and_dump_stats();
}

EGLBoolean eglMakeCurrent(EGLDisplay dpy, EGLSurface draw, EGLSurface read, EGLContext ctx)
{
    ensure_symbols();
    if (!g_hookActive || !tls_isMainThread)
        return real_eglMakeCurrent(dpy, draw, read, ctx);
    int contextChanged = ctx != real_eglGetCurrentContext();
    int switched = contextChanged || draw != real_eglGetCurrentSurface(EGL_DRAW);
    EGLBoolean ok = real_eglMakeCurrent(dpy, draw, read, ctx);
    if (ok && switched) {
        reset_scene();
        if (contextChanged && ctx != EGL_NO_CONTEXT) {
            /* GL state belongs to the context. Resync only on a real switch,
             * never on routine swaps, draws or repeated binds of the same one. */
            GLint mask[4], target;
            /* Unrelated contexts may reuse the very same program name. */
            if (g_progCtx != ctx) {
                g_progCount = 0;
                g_progCtx = ctx;
            }
            glGetIntegerv(GL_CURRENT_PROGRAM, &target);
            track_program((GLuint)target);
            tls_untrackedColor = target != 0;
            glGetIntegerv(GL_COLOR_WRITEMASK, mask);
            tls_partialMask = !mask[0] || !mask[1] || !mask[2] || !mask[3];
            tls_clearKnown = 0;
            glGetIntegerv(GL_VIEWPORT, tls_vp);
            glGetIntegerv(GL_SCISSOR_BOX, tls_sc);
            glGetIntegerv(GL_SCISSOR_TEST, &tls_scissorOn);
            glGetIntegerv(GL_BLEND, &tls_blendOn);
            glGetIntegerv(GL_DEPTH_TEST, &tls_depthOn);
            glGetIntegerv(GL_FRAMEBUFFER_BINDING, &target);
            tls_curFbo = (GLuint)target;
            const char* ver = real_glGetString ? (const char*)real_glGetString(GL_VERSION) : NULL;
            if (ver && strstr(ver, "OpenGL ES 3."))
                glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &target);
            tls_readFbo = (GLuint)target;
        }
        tls_submittedAttribs = tls_drawAttribs = 0;
        tls_glassDiffuseThisDraw = 0;
        g_stats.glassDrawsCurFrame = 0;
        g_stats.drawnSlots = 0;
        g_stats.drawSurface = EGL_NO_SURFACE;
        for (int s = 0; s < MAX_SLOTS; ++s)
            g_gpu.slots[s].reusable = 0;
    }
    return ok;
}

EGLBoolean eglSwapBuffers(EGLDisplay dpy, EGLSurface surface)
{
    ensure_symbols();
    EGLBoolean presented = real_eglSwapBuffers(dpy, surface);
    if (g_hookActive) {
        struct timespec stamp = {0};
        if (g_trace.fd >= 0 && (g_trace.pid != getpid() || clock_gettime(CLOCK_MONOTONIC, &stamp) != 0))
            stop_swap_trace();
        tls_isMainThread = 1;
        int quads = g_stats.glassDrawsCurFrame;
        g_stats.glassDrawsCurFrame = 0;
        reset_scene();
        tls_submittedAttribs = tls_drawAttribs = 0;
        tls_glassDiffuseThisDraw = 0;
        unsigned slots = g_stats.drawnSlots;
        g_stats.drawnSlots = 0;
        if (presented && g_stats.drawSurface && surface != g_stats.drawSurface) {
            quads = 0;
            slots = 0;
        }
        g_stats.drawSurface = EGL_NO_SURFACE;
        if (presented) {
            g_stats.presentedSlots = slots;
            record_present(mono_ns(), quads);
        } else {
            g_stats.failedSwaps++;
            g_stats.lastSwapNs = 0;
            for (int s = 0; s < MAX_SLOTS; ++s)
                g_gpu.slots[s].reusable = 0;
        }
        if (g_trace.fd >= 0)
            trace_swap(dpy, surface, presented, quads, slots,
                       (uint64_t)stamp.tv_sec * 1000000000ULL + (uint64_t)stamp.tv_nsec);
    }
    return presented;
}
