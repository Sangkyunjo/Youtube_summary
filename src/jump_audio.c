// Capture Jump's named 7.1 loopback with Audio Queue Services. stdout is 48 kHz
// mono signed 16-bit PCM. No physical input or system device setting is used.
#include <AudioToolbox/AudioToolbox.h>
#include <CoreAudio/CoreAudio.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

enum { channels = 8, frames = 1024 };

static CFStringRef jump_uid(void) {
    AudioObjectPropertyAddress property = {kAudioHardwarePropertyDevices,
        kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain};
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &property, 0, NULL, &size))
        return NULL;
    AudioDeviceID *devices = malloc(size);
    CFStringRef uid = NULL;
    if (devices && !AudioObjectGetPropertyData(kAudioObjectSystemObject, &property, 0, NULL, &size, devices)) {
        for (UInt32 i = 0; i < size / sizeof(*devices); i++) {
            CFStringRef name = NULL;
            UInt32 bytes = sizeof(name);
            property.mSelector = kAudioObjectPropertyName;
            if (AudioObjectGetPropertyData(devices[i], &property, 0, NULL, &bytes, &name) || !name)
                continue;
            Boolean match = CFEqual(name, CFSTR("Jump Desktop Audio"));
            CFRelease(name);
            if (match) {
                property.mSelector = kAudioDevicePropertyDeviceUID;
                if (AudioObjectGetPropertyData(devices[i], &property, 0, NULL, &bytes, &uid))
                    uid = NULL;
                break;
            }
        }
    }
    free(devices);
    return uid;
}

static void capture(void *context, AudioQueueRef queue, AudioQueueBufferRef buffer,
                    const AudioTimeStamp *timestamp, UInt32 packets,
                    const AudioStreamPacketDescription *descriptions) {
    const int16_t *in = buffer->mAudioData;
    size_t count = buffer->mAudioDataByteSize / (channels * sizeof(*in));
    int16_t mono[frames];
    if (count > frames) _exit(2);
    for (size_t i = 0; i < count; i++, in += channels) {
        // Stereo mid plus center and surrounds. Omit the effects (LFE) channel.
        int mixed = (in[0] + in[1] + in[4] + in[5] + in[6] + in[7]) / 2 + in[2];
        mono[i] = mixed > INT16_MAX ? INT16_MAX : mixed < INT16_MIN ? INT16_MIN : mixed;
    }
    size_t left = count * sizeof(*mono);
    const char *data = (const char *)mono;
    while (left) {
        ssize_t written = write(STDOUT_FILENO, data, left);
        if (written < 0 && errno == EINTR) continue;
        if (written <= 0) _exit(2);
        left -= written;
        data += written;
    }
    if (AudioQueueEnqueueBuffer(queue, buffer, 0, NULL)) _exit(2);
}

static void check(OSStatus error, const char *step) {
    if (error) {
        fprintf(stderr, "Jump Desktop Audio %s failed (%d)\n", step, (int)error);
        exit(1);
    }
}

int main(void) {
    CFStringRef uid = jump_uid();
    if (!uid) { fputs("Jump Desktop Audio unavailable\n", stderr); return 1; }
    AudioStreamBasicDescription pcm = {
        .mSampleRate = 48000, .mFormatID = kAudioFormatLinearPCM,
        .mFormatFlags = kLinearPCMFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
        .mFramesPerPacket = 1, .mChannelsPerFrame = channels, .mBitsPerChannel = 16,
        .mBytesPerFrame = channels * 2, .mBytesPerPacket = channels * 2
    };
    AudioQueueRef queue;
    check(AudioQueueNewInput(&pcm, capture, NULL, NULL, NULL, 0, &queue), "create input");
    check(AudioQueueSetProperty(queue, kAudioQueueProperty_CurrentDevice, &uid, sizeof(uid)), "select device");
    CFRelease(uid);
    for (int i = 0; i < 8; i++) {
        AudioQueueBufferRef buffer;
        check(AudioQueueAllocateBuffer(queue, frames * pcm.mBytesPerFrame, &buffer), "allocate buffer");
        check(AudioQueueEnqueueBuffer(queue, buffer, 0, NULL), "enqueue buffer");
    }
    check(AudioQueueStart(queue, NULL), "start input");
    for (;;) pause();  // The recorder closes the pipe on completion or interruption.
}
