// h3_bc7_encoder.cpp - High-speed OpenMP BC7 Mode 6 (7777.1+4bit) encoder for H3BC7Z01
// Reads raw RGBA32 from stdin or file, outputs raw BC7 blocks (or H3BC7Z01 with zlib).
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>
#include <zlib.h>
#include <zstd.h>
#ifdef _OPENMP
#include <omp.h>
#endif

static constexpr int kWeights4[16] = {0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64};

static inline int ClampInt(int v, int lo, int hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline uint8_t Interp8(int e0, int e1, int w) {
    return static_cast<uint8_t>(((64 - w) * e0 + w * e1 + 32) >> 6);
}

static void PackMode6(uint8_t out[16],
                      const int e0[4], const int e1[4],
                      int p0, int p1,
                      const uint8_t idx[16]) {
    std::memset(out, 0, 16);
    int bitPos = 0;
    auto writeBits = [&](uint32_t v, int cnt) {
        for (int i = 0; i < cnt; ++i) {
            if ((v >> i) & 1u) {
                out[bitPos >> 3] |= static_cast<uint8_t>(1u << (bitPos & 7));
            }
            ++bitPos;
        }
    };
    int a0[4] = {e0[0], e0[1], e0[2], e0[3]};
    int a1[4] = {e1[0], e1[1], e1[2], e1[3]};
    int ap0 = p0, ap1 = p1;
    uint8_t fixIdx[16];
    if (idx[0] >= 8) {
        for (int c = 0; c < 4; ++c) std::swap(a0[c], a1[c]);
        std::swap(ap0, ap1);
        for (int i = 0; i < 16; ++i) fixIdx[i] = static_cast<uint8_t>(15 - idx[i]);
    } else {
        std::memcpy(fixIdx, idx, 16);
    }
    writeBits(0x40u, 7);
    writeBits(static_cast<uint32_t>(a0[0] >> 1), 7);
    writeBits(static_cast<uint32_t>(a1[0] >> 1), 7);
    writeBits(static_cast<uint32_t>(a0[1] >> 1), 7);
    writeBits(static_cast<uint32_t>(a1[1] >> 1), 7);
    writeBits(static_cast<uint32_t>(a0[2] >> 1), 7);
    writeBits(static_cast<uint32_t>(a1[2] >> 1), 7);
    writeBits(static_cast<uint32_t>(a0[3] >> 1), 7);
    writeBits(static_cast<uint32_t>(a1[3] >> 1), 7);
    writeBits(static_cast<uint32_t>(ap0 & 1), 1);
    writeBits(static_cast<uint32_t>(ap1 & 1), 1);
    writeBits(fixIdx[0] & 7u, 3);
    for (int i = 1; i < 16; ++i) {
        writeBits(fixIdx[i] & 15u, 4);
    }
}

static void EncodeBlockMode6(const uint8_t rgba[64], uint8_t out[16]) {
    // 1. Check fully transparent or solid block
    bool allZeroA = true;
    bool allSame = true;
    for (int i = 0; i < 16; ++i) {
        if (rgba[i * 4 + 3] != 0) allZeroA = false;
        if (i > 0 && std::memcmp(rgba + i * 4, rgba, 4) != 0) allSame = false;
    }
    if (allZeroA) {
        int z[4] = {0, 0, 0, 0};
        uint8_t idx[16] = {};
        PackMode6(out, z, z, 0, 0, idx);
        return;
    }
    if (allSame) {
        int c[4] = {rgba[0], rgba[1], rgba[2], rgba[3]};
        int bestErr = 1 << 30;
        int bestE0[4] = {}, bestE1[4] = {}, bp0 = 0, bp1 = 0;
        uint8_t idx[16] = {};
        for (int p = 0; p < 2; ++p) {
            int q[4];
            int err = 0;
            for (int k = 0; k < 4; ++k) {
                int v = ((c[k] - p + 1) >> 1);
                v = ClampInt(v, 0, 127);
                q[k] = (v << 1) | p;
                int d = q[k] - c[k];
                err += d * d;
            }
            if (err < bestErr) {
                bestErr = err;
                std::memcpy(bestE0, q, sizeof(q));
                std::memcpy(bestE1, q, sizeof(q));
                bp0 = bp1 = p;
            }
        }
        PackMode6(out, bestE0, bestE1, bp0, bp1, idx);
        return;
    }

    // 2. Principal axis initialization (weighted by alpha for RGB)
    float mean[4] = {0, 0, 0, 0};
    float wSum = 0.0f;
    for (int i = 0; i < 16; ++i) {
        float w = 0.15f + (rgba[i * 4 + 3] / 255.0f);
        wSum += w;
        for (int k = 0; k < 4; ++k) mean[k] += rgba[i * 4 + k] * w;
    }
    for (int k = 0; k < 4; ++k) mean[k] /= wSum;

    // Power iteration for principal direction in 4D RGBA space
    float dir[4] = {1.0f, 1.0f, 1.0f, 1.0f};
    float minV[4] = {255, 255, 255, 255}, maxV[4] = {0, 0, 0, 0};
    for (int i = 0; i < 16; ++i) {
        for (int k = 0; k < 4; ++k) {
            float v = rgba[i * 4 + k];
            if (v < minV[k]) minV[k] = v;
            if (v > maxV[k]) maxV[k] = v;
        }
    }
    for (int k = 0; k < 4; ++k) dir[k] = maxV[k] - minV[k];
    float len = std::sqrt(dir[0]*dir[0] + dir[1]*dir[1] + dir[2]*dir[2] + dir[3]*dir[3]);
    if (len > 1e-4f) {
        for (int k = 0; k < 4; ++k) dir[k] /= len;
        for (int it = 0; it < 4; ++it) {
            float nxt[4] = {0, 0, 0, 0};
            for (int i = 0; i < 16; ++i) {
                float d[4];
                float dot = 0.0f;
                for (int k = 0; k < 4; ++k) {
                    d[k] = rgba[i * 4 + k] - mean[k];
                    dot += d[k] * dir[k];
                }
                for (int k = 0; k < 4; ++k) nxt[k] += d[k] * dot;
            }
            float nl = std::sqrt(nxt[0]*nxt[0] + nxt[1]*nxt[1] + nxt[2]*nxt[2] + nxt[3]*nxt[3]);
            if (nl < 1e-4f) break;
            for (int k = 0; k < 4; ++k) dir[k] = nxt[k] / nl;
        }
    }

    float tMin = 1e9f, tMax = -1e9f;
    for (int i = 0; i < 16; ++i) {
        float dot = 0.0f;
        for (int k = 0; k < 4; ++k) dot += (rgba[i * 4 + k] - mean[k]) * dir[k];
        if (dot < tMin) tMin = dot;
        if (dot > tMax) tMax = dot;
    }

    float f0[4], f1[4];
    for (int k = 0; k < 4; ++k) {
        f0[k] = std::clamp(mean[k] + dir[k] * tMin, 0.0f, 255.0f);
        f1[k] = std::clamp(mean[k] + dir[k] * tMax, 0.0f, 255.0f);
    }

    // 3. 2 rounds of least-squares endpoint refinement
    uint8_t curIdx[16] = {};
    for (int iter = 0; iter < 3; ++iter) {
        float span[4];
        float denom = 0.0f;
        for (int k = 0; k < 4; ++k) {
            span[k] = f1[k] - f0[k];
            denom += span[k] * span[k];
        }
        float invDenom = (denom > 1e-4f) ? (1.0f / denom) : 0.0f;
        float a00 = 0, a01 = 0, a11 = 0;
        float b0[4] = {}, b1[4] = {};
        for (int i = 0; i < 16; ++i) {
            float dot = 0.0f;
            for (int k = 0; k < 4; ++k) dot += (rgba[i * 4 + k] - f0[k]) * span[k];
            float t = std::clamp(dot * invDenom, 0.0f, 1.0f);
            int q = ClampInt(static_cast<int>(t * 15.0f + 0.5f), 0, 15);
            curIdx[i] = static_cast<uint8_t>(q);
            float w1 = kWeights4[q] / 64.0f;
            float w0 = 1.0f - w1;
            a00 += w0 * w0;
            a01 += w0 * w1;
            a11 += w1 * w1;
            for (int k = 0; k < 4; ++k) {
                float v = rgba[i * 4 + k];
                b0[k] += w0 * v;
                b1[k] += w1 * v;
            }
        }
        float det = a00 * a11 - a01 * a01;
        if (det > 1e-4f) {
            float invDet = 1.0f / det;
            for (int k = 0; k < 4; ++k) {
                f0[k] = std::clamp((a11 * b0[k] - a01 * b1[k]) * invDet, 0.0f, 255.0f);
                f1[k] = std::clamp((a00 * b1[k] - a01 * b0[k]) * invDet, 0.0f, 255.0f);
            }
        }
    }

    // 4. Quantize endpoints with all 4 (p0, p1) parity combos and pick minimal exact error
    uint64_t bestErr = ~0ull;
    int bestE0[4] = {}, bestE1[4] = {}, bestP0 = 0, bestP1 = 0;
    uint8_t bestIdx[16] = {};

    for (int p0 = 0; p0 < 2; ++p0) {
        int qe0[4];
        for (int k = 0; k < 4; ++k) {
            int q = ClampInt(static_cast<int>(std::lround((f0[k] - p0) * 0.5f)), 0, 127);
            qe0[k] = (q << 1) | p0;
        }
        for (int p1 = 0; p1 < 2; ++p1) {
            int qe1[4];
            for (int k = 0; k < 4; ++k) {
                int q = ClampInt(static_cast<int>(std::lround((f1[k] - p1) * 0.5f)), 0, 127);
                qe1[k] = (q << 1) | p1;
            }
            uint8_t pal[16][4];
            for (int j = 0; j < 16; ++j) {
                for (int k = 0; k < 4; ++k) pal[j][k] = Interp8(qe0[k], qe1[k], kWeights4[j]);
            }
            uint64_t totalErr = 0;
            uint8_t tmpIdx[16];
            for (int i = 0; i < 16; ++i) {
                const uint8_t* px = rgba + i * 4;
                uint32_t minE = ~0u;
                uint8_t bestJ = 0;
                for (int j = 0; j < 16; ++j) {
                    int dr = int(px[0]) - int(pal[j][0]);
                    int dg = int(px[1]) - int(pal[j][1]);
                    int db = int(px[2]) - int(pal[j][2]);
                    int da = int(px[3]) - int(pal[j][3]);
                    uint32_t e = uint32_t(dr*dr + dg*dg + db*db + da*da * 2);
                    if (e < minE) { minE = e; bestJ = static_cast<uint8_t>(j); }
                }
                tmpIdx[i] = bestJ;
                totalErr += minE;
                if (totalErr >= bestErr) break;
            }
            if (totalErr < bestErr) {
                bestErr = totalErr;
                std::memcpy(bestE0, qe0, sizeof(qe0));
                std::memcpy(bestE1, qe1, sizeof(qe1));
                bestP0 = p0; bestP1 = p1;
                std::memcpy(bestIdx, tmpIdx, 16);
            }
        }
    }
    PackMode6(out, bestE0, bestE1, bestP0, bestP1, bestIdx);
}

static bool EncodeRgbaToH3Bc7Z01(const uint8_t* rgba, uint32_t w, uint32_t h,
                                 std::vector<uint8_t>& outFile) {
    if (w == 0 || h == 0) return false;
    uint32_t aw = (w + 3u) & ~3u;
    uint32_t ah = (h + 3u) & ~3u;
    uint32_t bw = aw / 4u;
    uint32_t bh = ah / 4u;
    std::vector<uint8_t> blocks(size_t(bw) * size_t(bh) * 16u);

    #pragma omp parallel for schedule(dynamic, 4)
    for (int by = 0; by < int(bh); ++by) {
        for (uint32_t bx = 0; bx < bw; ++bx) {
            uint8_t tile[64];
            for (int py = 0; py < 4; ++py) {
                uint32_t sy = std::min<uint32_t>(uint32_t(by) * 4u + py, h - 1u);
                for (int px = 0; px < 4; ++px) {
                    uint32_t sx = std::min<uint32_t>(bx * 4u + px, w - 1u);
                    const uint8_t* s = rgba + (size_t(sy) * w + sx) * 4u;
                    uint8_t* d = tile + (py * 4 + px) * 4;
                    d[0] = s[0]; d[1] = s[1]; d[2] = s[2]; d[3] = s[3];
                }
            }
            EncodeBlockMode6(tile, blocks.data() + (size_t(by) * bw + bx) * 16u);
        }
    }

    uLongf compBound = compressBound(static_cast<uLong>(blocks.size()));
    outFile.resize(24u + compBound);
    std::memcpy(outFile.data(), "H3BC7Z01", 8);
    auto putLe32 = [&](size_t off, uint32_t v) {
        outFile[off + 0] = uint8_t(v & 0xFFu);
        outFile[off + 1] = uint8_t((v >> 8) & 0xFFu);
        outFile[off + 2] = uint8_t((v >> 16) & 0xFFu);
        outFile[off + 3] = uint8_t((v >> 24) & 0xFFu);
    };
    putLe32(8, w);
    putLe32(12, h);
    putLe32(16, aw);
    putLe32(20, ah);
    uLongf compSize = compBound;
    if (compress2(outFile.data() + 24u, &compSize, blocks.data(), static_cast<uLong>(blocks.size()), 6) != Z_OK) {
        return false;
    }
    outFile.resize(24u + compSize);
    return true;
}

int main(int argc, char** argv) {
    // CLI: h3_bc7_encoder.exe <w> <h> <in_rgba_raw> <out_h3bc7>
    if (argc != 5) {
        std::cerr << "Usage: h3_bc7_encoder <w> <h> <in_rgba> <out_h3bc7>\n";
        return 2;
    }
    uint32_t w = static_cast<uint32_t>(std::stoul(argv[1]));
    uint32_t h = static_cast<uint32_t>(std::stoul(argv[2]));
    std::ifstream in(argv[3], std::ios::binary);
    if (!in) return 3;
    std::vector<uint8_t> rgba(size_t(w) * size_t(h) * 4u);
    in.read(reinterpret_cast<char*>(rgba.data()), static_cast<std::streamsize>(rgba.size()));
    if (!in) return 4;
    std::vector<uint8_t> outFile;
    if (!EncodeRgbaToH3Bc7Z01(rgba.data(), w, h, outFile)) return 5;
    std::ofstream out(argv[4], std::ios::binary);
    if (!out) return 6;
    out.write(reinterpret_cast<const char*>(outFile.data()), static_cast<std::streamsize>(outFile.size()));
    return out ? 0 : 7;
}

extern "C" __declspec(dllexport) int h3_encode_rgba_to_bc7z01(
    const uint8_t* rgba, uint32_t w, uint32_t h,
    uint8_t* outBuf, uint32_t outCap, uint32_t* outLen) {
    if (!rgba || !outBuf || !outLen || w == 0 || h == 0) return -1;
    std::vector<uint8_t> tmp;
    if (!EncodeRgbaToH3Bc7Z01(rgba, w, h, tmp)) return -2;
    *outLen = static_cast<uint32_t>(tmp.size());
    if (tmp.size() > outCap) return -3;
    std::memcpy(outBuf, tmp.data(), tmp.size());
    return 0;
}



static bool CompressZstdWithChecksum(const uint8_t* src, size_t srcLen, std::vector<uint8_t>& outComp, int level) {
    size_t bound = ZSTD_compressBound(srcLen);
    outComp.resize(bound);
    ZSTD_CCtx* cctx = ZSTD_createCCtx();
    if (!cctx) return false;
    ZSTD_CCtx_setParameter(cctx, ZSTD_c_compressionLevel, level);
    ZSTD_CCtx_setParameter(cctx, ZSTD_c_checksumFlag, 1);
    size_t csz = ZSTD_compress2(cctx, outComp.data(), bound, src, srcLen);
    ZSTD_freeCCtx(cctx);
    if (ZSTD_isError(csz)) return false;
    outComp.resize(csz);
    return true;
}

static bool EncodeRgbaToH3Bc7Z02(const uint8_t* rgba, uint32_t w, uint32_t h, std::vector<uint8_t>& outFile, int level = 19) {
    std::vector<uint8_t> tmpZ01;
    if (!EncodeRgbaToH3Bc7Z01(rgba, w, h, tmpZ01)) return false;
    // Decompress blocks or better yet: encode directly? Let's uncompress zlib blocks once or keep simple:
    uint32_t aw = (w + 3u) & ~3u;
    uint32_t ah = (h + 3u) & ~3u;
    size_t rawLen = size_t(aw / 4u) * size_t(ah / 4u) * 16u;
    std::vector<uint8_t> blocks(rawLen);
    uLongf destLen = static_cast<uLongf>(rawLen);
    if (uncompress(blocks.data(), &destLen, tmpZ01.data() + 24u, static_cast<uLong>(tmpZ01.size() - 24u)) != Z_OK || destLen != rawLen) {
        return false;
    }
    std::vector<uint8_t> comp;
    if (!CompressZstdWithChecksum(blocks.data(), blocks.size(), comp, level)) return false;
    outFile.resize(24u + comp.size());
    std::memcpy(outFile.data(), "H3BC7Z02", 8);
    std::memcpy(outFile.data() + 8, tmpZ01.data() + 8, 16);
    std::memcpy(outFile.data() + 24, comp.data(), comp.size());
    return true;
}

extern "C" __declspec(dllexport) int h3_encode_rgba_to_bc7z02(
    const uint8_t* rgba, uint32_t w, uint32_t h,
    uint8_t* outBuf, uint32_t outCap, uint32_t* outLen, int level) {
    if (!rgba || !outBuf || !outLen || w == 0 || h == 0) return -1;
    std::vector<uint8_t> tmp;
    if (!EncodeRgbaToH3Bc7Z02(rgba, w, h, tmp, level)) return -2;
    *outLen = static_cast<uint32_t>(tmp.size());
    if (tmp.size() > outCap) return -3;
    std::memcpy(outBuf, tmp.data(), tmp.size());
    return 0;
}

extern "C" __declspec(dllexport) int h3_zstd_compress(
    const uint8_t* src, uint32_t srcLen,
    uint8_t* dst, uint32_t dstCap, uint32_t* outLen, int level) {
    if (!src || !dst || !outLen) return -1;
    std::vector<uint8_t> comp;
    if (!CompressZstdWithChecksum(src, srcLen, comp, level)) return -2;
    *outLen = static_cast<uint32_t>(comp.size());
    if (comp.size() > dstCap) return -3;
    std::memcpy(dst, comp.data(), comp.size());
    return 0;
}

extern "C" __declspec(dllexport) int h3_zstd_decompress(
    const uint8_t* src, uint32_t srcLen,
    uint8_t* dst, uint32_t dstCap, uint32_t* outLen) {
    if (!src || !dst || !outLen) return -1;
    size_t dsz = ZSTD_decompress(dst, dstCap, src, srcLen);
    if (ZSTD_isError(dsz)) return -2;
    *outLen = static_cast<uint32_t>(dsz);
    return 0;
}
