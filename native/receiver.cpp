// SPDX-License-Identifier: GPL-3.0-only
// One process per session. The parent owns HTTPS, rendering and all input.
#include <Limelight.h>

#include <atomic>
#include <charconv>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string_view>
#include <thread>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#else
#include <cerrno>
#include <csignal>
#include <fcntl.h>
#include <poll.h>
#include <unistd.h>
#endif

namespace {
using namespace std::chrono_literals;
constexpr int maxFrame = 32 * 1024 * 1024;
using Field = char[256];
using Startup = Field[12];

void quiet(const char*, ...) {} // Library diagnostics would corrupt stdout.

bool readStartup(Startup& lines) {
    for (auto& line : lines) {
        size_t used = 0;
        for (;;) {
            int c = std::fgetc(stdin);
            if (c == '\n') break;
            if (c < 33 || c > 126 || used == sizeof(line) - 1) return false;
            line[used++] = static_cast<char>(c);
        }
        line[used] = '\0';
    }
    return true;
}

template <class T>
bool number(std::string_view text, T& out, int base = 10) {
    const auto end = text.data() + text.size();
    auto result = std::from_chars(text.data(), end, out, base);
    return result.ec == std::errc{} && result.ptr == end;
}

void bigEndian(char* dest, uint32_t value) {
    for (int i = 3; i >= 0; --i) {
        dest[i] = static_cast<char>(value & 255);
        value >>= 8;
    }
}

bool configure(const Startup& lines, SERVER_INFORMATION& server, STREAM_CONFIGURATION& stream) {
    LiInitializeServerInformation(&server);
    LiInitializeStreamConfiguration(&stream);
    if (std::strcmp(lines[0], "VTM1") || !*lines[1] || !*lines[2] ||
        (*lines[4] && std::strncmp(lines[4], "rtsp://", 7) != 0) ||
        !number(lines[5], server.serverCodecModeSupport) || !(server.serverCodecModeSupport & SCM_HEVC) ||
        !number(lines[6], stream.width) || stream.width < 2 || stream.width > 16384 ||
        !number(lines[7], stream.height) || stream.height < 2 || stream.height > 16384 ||
        (stream.width | stream.height) & 1 ||
        !number(lines[8], stream.fps) || stream.fps < 1 || stream.fps > 240 ||
        !number(lines[9], stream.bitrate) || stream.bitrate < 1 || stream.bitrate > 1000000)
        return false;

    server.address = lines[1];
    server.serverInfoAppVersion = lines[2];
    server.serverInfoGfeVersion = *lines[3] ? lines[3] : nullptr;
    server.rtspSessionUrl = *lines[4] ? lines[4] : nullptr;
    stream.packetSize = 1024;
    stream.streamingRemotely = STREAM_CFG_AUTO;
    stream.supportedVideoFormats = VIDEO_FORMAT_H265;
    stream.audioConfiguration = AUDIO_CONFIGURATION_STEREO;
    stream.clientRefreshRateX100 = stream.fps * 100;
    stream.colorSpace = COLORSPACE_REC_709;
    stream.colorRange = COLOR_RANGE_LIMITED;
    stream.encryptionFlags = static_cast<int>(ENCFLG_ALL);

    int64_t keyId;
    if (std::strlen(lines[10]) != 32 || !number(lines[11], keyId) ||
        keyId < INT32_MIN || keyId > UINT32_MAX) return false;
    bigEndian(stream.remoteInputAesIv, static_cast<uint32_t>(keyId));
    for (int i = 0; i < 16; ++i) {
        unsigned byte;
        if (!number({lines[10] + 2 * i, 2}, byte, 16)) return false;
        stream.remoteInputAesKey[i] = static_cast<char>(byte);
    }
    return true;
}

// Reuse the largest allocation across frames. Submit VPS, SPS, PPS and slice
// fragments in wire order in one pipe write, off the UDP receive thread.
struct Frame {
    std::unique_ptr<char[]> data;
    int capacity = 0;
    bool pack(const DECODE_UNIT& du) {
        if (du.fullLength <= 0 || du.fullLength > maxFrame) return false;
        if (du.fullLength > capacity) {
            data.reset(new char[du.fullLength + 4]);
            capacity = du.fullLength;
        }
        bigEndian(data.get(), static_cast<uint32_t>(du.fullLength));
        int used = 0;
        for (auto p = du.bufferList; p; p = p->next) {
            if (!p->data || p->length <= 0 || p->length > du.fullLength - used) return false;
            std::memcpy(data.get() + 4 + used, p->data, p->length);
            used += p->length;
        }
        return used == du.fullLength;
    }
};

std::atomic<bool> stopping{false}, connected{false}, finished{false};
std::atomic<int> disconnectCode{0};
#ifdef _WIN32
HANDLE outputThread;
#endif

void terminated(int error) {
    disconnectCode = error;
    stopping = true;
}

void stageFailed(int stage, int error) {
    if (!stopping) std::fprintf(stderr, "Moonlight %s failed (%d)\n", LiGetStageName(stage), error);
}

int setupVideo(int format, int, int, int, void*, int) {
    return format == VIDEO_FORMAT_H265 ? 0 : -1;
}

int command() {
#ifdef _WIN32
    DWORD available;
    if (!PeekNamedPipe(GetStdHandle(STD_INPUT_HANDLE), nullptr, 0, nullptr, &available, nullptr))
        return EOF;
    if (!available) return 0;
#else
    pollfd input{STDIN_FILENO, POLLIN, 0};
    int ready = poll(&input, 1, 0);
    if (!ready || (ready < 0 && errno == EINTR)) return 0;
    if (ready < 0) return EOF;
#endif
    return std::fgetc(stdin);
}

void monitor() {
    bool wantIdr = false;
    while (!finished) {
        if (!stopping) {
            int c = command();
            if (c == EOF || c == 'Q') stopping = true;
            if (c == 'I') wantIdr = true;
        }
        if (stopping) {
            if (connected) {
                LiWakeWaitForVideoFrame();
#ifdef _WIN32
                // The parent can close stdin while a large pipe write is blocked.
                CancelSynchronousIo(outputThread);
#endif
            } else {
                LiInterruptConnection();
            }
        } else if (connected && wantIdr) {
            LiRequestIdrFrame();
            wantIdr = false;
        }
        std::this_thread::sleep_for(10ms);
    }
}

bool writeFrame(const char* bytes, int remaining) {
    while (remaining && !stopping) {
#ifdef _WIN32
        DWORD n;
        if (!WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), bytes, static_cast<DWORD>(remaining), &n, nullptr) ||
            !n) return false;
#else
        auto n = write(STDOUT_FILENO, bytes, remaining);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && errno == EAGAIN) {
            pollfd output{STDOUT_FILENO, POLLOUT, 0};
            if (poll(&output, 1, 25) < 0 && errno != EINTR) return false;
            continue;
        }
        if (n <= 0) return false;
#endif
        bytes += n;
        remaining -= static_cast<int>(n);
    }
    return true;
}

int receive(SERVER_INFORMATION& server, STREAM_CONFIGURATION& stream) {
    CONNECTION_LISTENER_CALLBACKS listener;
    LiInitializeConnectionCallbacks(&listener);
    listener.stageFailed = stageFailed;
    listener.connectionTerminated = terminated;
    DECODER_RENDERER_CALLBACKS video;
    LiInitializeVideoCallbacks(&video);
    video.setup = setupVideo;
    video.capabilities = CAPABILITY_PULL_RENDERER;
    AUDIO_RENDERER_CALLBACKS audio;
    LiInitializeAudioCallbacks(&audio); // Default sink discards mandatory GameStream audio.
    audio.capabilities = CAPABILITY_DIRECT_SUBMIT | CAPABILITY_SLOW_OPUS_DECODER;

    std::thread control(monitor);
    int status = LiStartConnection(&server, &stream, &listener, &video, &audio, nullptr, 0, nullptr, 0);
    if (status != 0) { // Moonlight already called LiStopConnection on failure.
        finished = true;
        control.join();
        if (stopping) return 0;
        std::fprintf(stderr, "Moonlight connection failed (%d)\n", status);
        return 3;
    }
    connected = true;
    Frame frame;
    VIDEO_FRAME_HANDLE handle;
    PDECODE_UNIT du;
    while (!stopping && LiWaitForNextVideoFrame(&handle, &du)) {
        int result = DR_OK;
        try {
            if (!frame.pack(*du)) result = DR_NEED_IDR;
            else if (!writeFrame(frame.data.get(), 4 + du->fullLength)) stopping = true;
        } catch (const std::bad_alloc&) {
            std::fputs("Moonlight frame allocation failed\n", stderr);
            status = 4;
            stopping = true;
        }
        LiCompleteVideoFrame(handle, result);
    }
    finished = true;
    control.join();
    LiStopConnection();
    if (int error = disconnectCode.load()) {
        std::fprintf(stderr, "Moonlight disconnected (%d)\n", error);
        return 4;
    }
    return status;
}

bool check() {
    Startup lines = {"VTM1", "localhost", "7.1.431.-1", "3.23.0.74", "rtsp://127.0.0.2:48010",
                     "257", "1920", "1080", "60", "20000", "00112233445566778899aabbccddeeff", "-1"};
    STREAM_CONFIGURATION stream;
    SERVER_INFORMATION server;
    if (!configure(lines, server, stream) || stream.supportedVideoFormats != VIDEO_FORMAT_H265 ||
        std::memcmp(stream.remoteInputAesIv, "\xff\xff\xff\xff\0", 5) ||
        static_cast<unsigned char>(stream.remoteInputAesKey[15]) != 255 ||
        std::strcmp(LiGetLaunchUrlQueryParameters(), "&corever=1")) return false;
    char start[] = "\0\0\0\1", payload[] = "\x26\1";
    LENTRY part{nullptr, payload, 2, BUFFER_TYPE_PICDATA};
    LENTRY first{&part, start, 4, BUFFER_TYPE_VPS};
    DECODE_UNIT du{};
    du.bufferList = &first;
    du.fullLength = 6;
    Frame frame;
    if (!frame.pack(du) || std::memcmp(frame.data.get(), "\0\0\0\6\0\0\0\1\x26\1", 10)) return false;
    du.fullLength--;
    return !frame.pack(du);
}
} // namespace

int main(int argc, char** argv) {
    LiSetLoggingCallback(quiet);
    if (argc == 2 && !std::strcmp(argv[1], "--check")) return check() ? 0 : 1;
    if (argc != 1) return 2;
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 ||
        !DuplicateHandle(GetCurrentProcess(), GetCurrentThread(), GetCurrentProcess(), &outputThread,
                         0, FALSE, DUPLICATE_SAME_ACCESS)) return 2;
#else
    std::signal(SIGPIPE, SIG_IGN);
    if (fcntl(STDOUT_FILENO, F_SETFL, fcntl(STDOUT_FILENO, F_GETFL) | O_NONBLOCK) < 0) return 2;
#endif
    std::setvbuf(stdin, nullptr, _IONBF, 0);
    Startup lines{};
    SERVER_INFORMATION server;
    STREAM_CONFIGURATION stream;
    if (!readStartup(lines) || !configure(lines, server, stream)) {
        std::fputs("Invalid Moonlight startup data or missing HEVC support\n", stderr);
        return 2;
    }
    return receive(server, stream);
}
