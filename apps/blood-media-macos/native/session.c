// Framework bindings for the opt-in macOS host. Only owned CoreMedia objects
// survive a call. The synchronous interface has one outstanding sample per session.
#include <VideoToolbox/VideoToolbox.h>
#include <pthread.h>
#include <string.h>

typedef struct {
    uint64_t id;
    size_t width, height;
    VTCompressionSessionRef encoder;
    VTDecompressionSessionRef decoder;
    CMVideoFormatDescriptionRef format;
    CMSampleBufferRef sample;
    CVPixelBufferRef image;
    CMTime duration, next;
    CFStringRef atom;
} Session;

// Never expose CoreFoundation pointers to the host. Bind each handle to a
// generation and serialize access, including close vs. an in-flight callback.
enum { MAX_SESSIONS = 32 };
static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
static Session slots[MAX_SESSIONS];
static uint64_t generation;

static Session *lookup(uint64_t id) {
    Session *s = &slots[id % MAX_SESSIONS];
    return id && s->id == id ? s : NULL;
}

static Session *reserve(uint32_t width, uint32_t height) {
    if (!width || !height || (width | height) & 1 || width > 4096 || height > 4096)
        return NULL;
    for (unsigned i = 0; i < MAX_SESSIONS; ++i) {
        if (!slots[i].id) {
            slots[i] = (Session){ .id = ++generation * MAX_SESSIONS + i,
                                  .width = width, .height = height };
            return &slots[i];
        }
    }
    return NULL;
}

static void dispose(Session *s) {
    if (s->encoder) {
        VTCompressionSessionInvalidate(s->encoder);
        CFRelease(s->encoder);
    }
    if (s->decoder) {
        VTDecompressionSessionInvalidate(s->decoder);
        CFRelease(s->decoder);
    }
    if (s->format) CFRelease(s->format);
    if (s->sample) CFRelease(s->sample);
    if (s->image) CVPixelBufferRelease(s->image);
    *s = (Session){0};
}

void bmedia_vt_close(uint64_t id) {
    pthread_mutex_lock(&mutex);
    Session *s = lookup(id);
    if (s) dispose(s);
    pthread_mutex_unlock(&mutex);
}

static CFDictionaryRef dictionary(CFStringRef key, CFTypeRef value) {
    return CFDictionaryCreate(NULL, (const void **)&key, (const void **)&value, 1,
                              &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
}

static CFDictionaryRef pixel_attributes(void) {
    int32_t format = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
    CFNumberRef value = CFNumberCreate(NULL, kCFNumberSInt32Type, &format);
    CFDictionaryRef attrs = dictionary(kCVPixelBufferPixelFormatTypeKey, value);
    CFRelease(value);
    return attrs;
}

static bool accelerated(VTSessionRef session, CFStringRef key) {
    CFTypeRef value = NULL;
    OSStatus status = VTSessionCopyProperty(session, key, NULL, &value);
    bool ok = !status && value == kCFBooleanTrue;
    if (value) CFRelease(value);
    return ok;
}

static void encoded(void *ref, void *source, OSStatus status, VTEncodeInfoFlags flags,
                    CMSampleBufferRef sample) {
    (void)source;
    Session *s = ref;
    if (!status && !(flags & kVTEncodeInfo_FrameDropped) && sample && !s->sample &&
        CMSampleBufferDataIsReady(sample))
        s->sample = (CMSampleBufferRef)CFRetain(sample);
}

static bool number(VTSessionRef session, CFStringRef key, int64_t value) {
    CFNumberRef n = CFNumberCreate(NULL, kCFNumberSInt64Type, &value);
    OSStatus status = VTSessionSetProperty(session, key, n);
    CFRelease(n);
    return !status;
}

static bool create_encoder(Session *s, uint32_t codec, uint32_t num, uint32_t den,
                           uint32_t gop, uint64_t bps, uint32_t quality) {
    if (codec > 1 || !num || !den || num > INT32_MAX || bps > INT32_MAX) return false;
    CFDictionaryRef spec = dictionary(kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder,
                                      kCFBooleanTrue);
    CFDictionaryRef attrs = pixel_attributes();
    OSStatus status = VTCompressionSessionCreate(NULL, (int32_t)s->width, (int32_t)s->height,
        codec ? kCMVideoCodecType_HEVC : kCMVideoCodecType_H264, spec, attrs, NULL,
        encoded, s, &s->encoder);
    CFRelease(attrs);
    CFRelease(spec);
    if (status) return false;
    VTCompressionSessionRef vt = s->encoder;
    s->atom = codec ? CFSTR("hvcC") : CFSTR("avcC");
    s->duration = CMTimeMake(den, (int32_t)num);
    s->next = kCMTimeZero;
    if (VTSessionSetProperty(vt, kVTCompressionPropertyKey_RealTime, kCFBooleanTrue) ||
        VTSessionSetProperty(vt, kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse) ||
        VTSessionSetProperty(vt, kVTCompressionPropertyKey_ProfileLevel,
            codec ? kVTProfileLevel_HEVC_Main_AutoLevel : kVTProfileLevel_H264_Baseline_AutoLevel) ||
        !number(vt, kVTCompressionPropertyKey_ExpectedFrameRate, (num + (uint64_t)den - 1) / den) ||
        (gop && !number(vt, kVTCompressionPropertyKey_MaxKeyFrameInterval, gop)))
        return false;
    if (bps) {
        if (!number(vt, kVTCompressionPropertyKey_AverageBitRate, (int64_t)bps)) return false;
    } else {
        double q = 1.0 - (double)quality / 5100.0;
        if (q < 0 || q > 1) return false;
        CFNumberRef n = CFNumberCreate(NULL, kCFNumberDoubleType, &q);
        status = VTSessionSetProperty(vt, kVTCompressionPropertyKey_Quality, n);
        CFRelease(n);
        if (status) return false;
    }
    return !VTCompressionSessionPrepareToEncodeFrames(vt) &&
           accelerated(vt, kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder);
}

uint64_t bmedia_vt_encoder(uint32_t codec, uint32_t w, uint32_t h, uint32_t num, uint32_t den,
                           uint32_t gop, uint64_t bps, uint32_t quality) {
    pthread_mutex_lock(&mutex);
    Session *s = reserve(w, h);
    if (s && !create_encoder(s, codec, num, den, gop, bps, quality)) dispose(s);
    uint64_t id = s ? s->id : 0;
    pthread_mutex_unlock(&mutex);
    return id;
}

static pthread_once_t once = PTHREAD_ONCE_INIT;
static uint32_t support;

static void probe(void) {
#if defined(__arm64__)
    for (uint32_t codec = 0; codec < 2; ++codec) {
        if (VTIsHardwareDecodeSupported(codec ? kCMVideoCodecType_HEVC : kCMVideoCodecType_H264))
            support |= 1u << (codec * 2);
        uint64_t id = bmedia_vt_encoder(codec, 640, 360, 30, 1, 60, 1000000, 0);
        if (id) {
            support |= 2u << (codec * 2);
            bmedia_vt_close(id);
        }
    }
#endif
}

uint32_t bmedia_vt_probe(void) {
    pthread_once(&once, probe);
    return support;
}

// The CPU interface is planar 4:2:0. The session's pixel buffer pool uses
// video-range NV12. Respect padding on each side of the transfer.
static bool transfer(Session *s, CVPixelBufferRef image, uint8_t *y, uint8_t *u, uint8_t *v,
                     size_t sy, size_t su, size_t sv, bool upload) {
    size_t w = s->width, h = s->height;
    CVPixelBufferLockFlags flags = upload ? 0 : kCVPixelBufferLock_ReadOnly;
    if (!image || CVPixelBufferGetPixelFormatType(image) != kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange ||
        CVPixelBufferGetPlaneCount(image) != 2 || CVPixelBufferGetWidth(image) != w ||
        CVPixelBufferGetHeight(image) != h || CVPixelBufferLockBaseAddress(image, flags))
        return false;
    uint8_t *luma = CVPixelBufferGetBaseAddressOfPlane(image, 0);
    uint8_t *uv = CVPixelBufferGetBaseAddressOfPlane(image, 1);
    size_t dy = CVPixelBufferGetBytesPerRowOfPlane(image, 0);
    size_t duv = CVPixelBufferGetBytesPerRowOfPlane(image, 1);
    bool ok = luma && uv && dy >= w && duv >= w;
    if (ok) {
        for (size_t row = 0; row < h; ++row) {
            if (upload) memcpy(luma + row * dy, y + row * sy, w);
            else memcpy(y + row * sy, luma + row * dy, w);
        }
        for (size_t row = 0; row < h / 2; ++row) {
            for (size_t x = 0; x < w / 2; ++x) {
                if (upload) {
                    uv[2*x] = u[x];
                    uv[2*x+1] = v[x];
                } else {
                    u[x] = uv[2*x];
                    v[x] = uv[2*x+1];
                }
            }
            uv += duv;
            u += su;
            v += sv;
        }
    }
    return !CVPixelBufferUnlockBaseAddress(image, flags) && ok;
}

// Return the packet length shifted left one bit, with the sync flag in bit 0.
uint64_t bmedia_vt_encode(uint64_t id, const uint8_t *y, size_t ny, const uint8_t *u, size_t nu,
                          const uint8_t *v, size_t nv, const uint64_t *strides, size_t count) {
    uint64_t result = 0;
    CVPixelBufferRef image = NULL;
    pthread_mutex_lock(&mutex);
    Session *s = lookup(id);
    if (!s || !s->encoder || count != 3 || strides[0] < s->width ||
        strides[1] < s->width / 2 || strides[2] < s->width / 2 ||
        ny / s->height < strides[0] || nu / (s->height / 2) < strides[1] ||
        nv / (s->height / 2) < strides[2]) goto done;
    if (s->sample) { CFRelease(s->sample); s->sample = NULL; }
    CVPixelBufferPoolRef pool = VTCompressionSessionGetPixelBufferPool(s->encoder);
    if (!pool || CVPixelBufferPoolCreatePixelBuffer(NULL, pool, &image) ||
        !transfer(s, image, (uint8_t *)y, (uint8_t *)u, (uint8_t *)v,
                  strides[0], strides[1], strides[2], true)) goto done;
    if (VTCompressionSessionEncodeFrame(s->encoder, image, s->next, s->duration, NULL, NULL, NULL) ||
        VTCompressionSessionCompleteFrames(s->encoder, kCMTimeInvalid) || !s->sample) goto done;
    s->next = CMTimeAdd(s->next, s->duration);
    CMBlockBufferRef data = CMSampleBufferGetDataBuffer(s->sample);
    if (!data) goto done;
    CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(s->sample, false);
    bool sync = !attachments || !CFArrayGetCount(attachments) ||
        !CFDictionaryContainsKey(CFArrayGetValueAtIndex(attachments, 0), kCMSampleAttachmentKey_NotSync);
    result = ((uint64_t)CMBlockBufferGetDataLength(data) << 1) | sync;
done:
    if (image) CVPixelBufferRelease(image);
    pthread_mutex_unlock(&mutex);
    return result;
}

static CFDataRef atom(Session *s) {
    if (!s || !s->sample) return NULL;
    CMFormatDescriptionRef format = CMSampleBufferGetFormatDescription(s->sample);
    CFDictionaryRef atoms = CMFormatDescriptionGetExtension(format,
        kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms);
    CFDataRef data = atoms ? CFDictionaryGetValue(atoms, s->atom) : NULL;
    return data && CFGetTypeID(data) == CFDataGetTypeID() ? data : NULL;
}

uint64_t bmedia_vt_extra_size(uint64_t id) {
    pthread_mutex_lock(&mutex);
    CFDataRef data = atom(lookup(id));
    uint64_t length = data ? (uint64_t)CFDataGetLength(data) : 0;
    pthread_mutex_unlock(&mutex);
    return length;
}

uint32_t bmedia_vt_copy_bytes(uint64_t id, uint32_t extra, uint8_t *dst, size_t length) {
    pthread_mutex_lock(&mutex);
    Session *s = lookup(id);
    bool ok = false;
    if (extra) {
        CFDataRef data = atom(s);
        if (data && length == (size_t)CFDataGetLength(data)) {
            memcpy(dst, CFDataGetBytePtr(data), length);
            ok = true;
        }
    } else if (s && s->sample) {
        CMBlockBufferRef bytes = CMSampleBufferGetDataBuffer(s->sample);
        ok = bytes && length == CMBlockBufferGetDataLength(bytes) &&
             !CMBlockBufferCopyDataBytes(bytes, 0, length, dst);
    }
    pthread_mutex_unlock(&mutex);
    return ok;
}

static void decoded(void *ref, void *source, OSStatus status, VTDecodeInfoFlags flags,
                    CVImageBufferRef image, CMTime pts, CMTime duration) {
    (void)source; (void)pts; (void)duration;
    Session *s = ref;
    if (!status && !(flags & kVTDecodeInfo_FrameDropped) && image && !s->image)
        s->image = CVPixelBufferRetain(image);
}

static bool create_decoder(Session *s, uint32_t codec, const uint8_t *sps, size_t ns,
                           const uint8_t *pps, size_t np, const uint8_t *vps, size_t nv) {
    const uint8_t *sets[] = { vps, sps, pps };
    size_t sizes[] = { nv, ns, np };
    if (codec > 1 || !ns || !np || (codec && !nv)) return false;
    OSStatus status = codec
        ? CMVideoFormatDescriptionCreateFromHEVCParameterSets(NULL, 3, sets, sizes, 4, NULL, &s->format)
        : CMVideoFormatDescriptionCreateFromH264ParameterSets(NULL, 2, sets+1, sizes+1, 4, &s->format);
    if (status) return false;
    CMVideoDimensions dim = CMVideoFormatDescriptionGetDimensions(s->format);
    if (dim.width != (int32_t)s->width || dim.height != (int32_t)s->height) return false;
    CFDictionaryRef spec = dictionary(kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder,
                                      kCFBooleanTrue);
    CFDictionaryRef attrs = pixel_attributes();
    VTDecompressionOutputCallbackRecord callback = { decoded, s };
    status = VTDecompressionSessionCreate(NULL, s->format, spec, attrs, &callback, &s->decoder);
    CFRelease(attrs);
    CFRelease(spec);
    return !status && accelerated(s->decoder, kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder);
}

uint64_t bmedia_vt_decoder(uint32_t codec, uint32_t w, uint32_t h, const uint8_t *sps, size_t ns,
                           const uint8_t *pps, size_t np, const uint8_t *vps, size_t nv) {
    pthread_mutex_lock(&mutex);
    Session *s = reserve(w, h);
    if (s && !create_decoder(s, codec, sps, ns, pps, np, vps, nv)) dispose(s);
    uint64_t id = s ? s->id : 0;
    pthread_mutex_unlock(&mutex);
    return id;
}

uint32_t bmedia_vt_decode(uint64_t id, const uint8_t *data, size_t length,
                          uint8_t *y, size_t ny, uint8_t *u, size_t nu, uint8_t *v, size_t nv) {
    bool ok = false;
    CMBlockBufferRef block = NULL;
    CMSampleBufferRef sample = NULL;
    pthread_mutex_lock(&mutex);
    Session *s = lookup(id);
    if (!s || !s->decoder || !length || ny != s->width * s->height || nu != ny/4 || nv != nu)
        goto done;
    if (CMBlockBufferCreateWithMemoryBlock(NULL, NULL, length, NULL, NULL, 0, length, 0, &block) ||
        CMBlockBufferReplaceDataBytes(data, block, 0, length) ||
        CMSampleBufferCreateReady(NULL, block, s->format, 1, 0, NULL, 1, &length, &sample))
        goto done;
    if (!VTDecompressionSessionDecodeFrame(s->decoder, sample, 0, NULL, NULL) &&
        !VTDecompressionSessionWaitForAsynchronousFrames(s->decoder) && s->image)
        ok = transfer(s, s->image, y, u, v, s->width, s->width/2, s->width/2, false);
    if (s->image) { CVPixelBufferRelease(s->image); s->image = NULL; }
done:
    if (sample) CFRelease(sample);
    if (block) CFRelease(block);
    pthread_mutex_unlock(&mutex);
    return ok;
}
