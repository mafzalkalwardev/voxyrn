using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

// Streams PCM from one render process tree. Stdout is binary, stderr is diagnostic.
public static class ProcessLoopback
{
    [StructLayout(LayoutKind.Sequential)]
    private struct ActivationParameters { public int Type, ProcessId, Mode; }

    [StructLayout(LayoutKind.Explicit, Size = 24)]
    private struct PropertyVariant
    {
        [FieldOffset(0)] public ushort Type;
        [FieldOffset(8)] public int Size;
        [FieldOffset(16)] public IntPtr Data;
    }

    [StructLayout(LayoutKind.Sequential, Pack = 2)]
    private struct WaveFormat
    {
        public ushort Tag, Channels;
        public uint SamplesPerSecond, BytesPerSecond;
        public ushort BlockAlignment, BitsPerSample, ExtraSize;
    }

    [ComImport, Guid("72A22D78-CDE4-431D-B8CC-843A71199B6D"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IActivationOperation
    {
        [PreserveSig] int GetActivateResult(out int result, [MarshalAs(UnmanagedType.IUnknown)] out object client);
    }

    [ComVisible(true), Guid("41D949AB-9862-444A-80F6-C261334DA5EB"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IActivationHandler
    {
        [PreserveSig] int ActivateCompleted(IActivationOperation operation);
    }

    [ComVisible(true), Guid("94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IAgileObject { }

    [ComVisible(true), ClassInterface(ClassInterfaceType.None)]
    public sealed class ActivationHandler : IActivationHandler, IAgileObject
    {
        public readonly ManualResetEvent Completed = new ManualResetEvent(false);
        public object Client;
        public int Result;

        public int ActivateCompleted(IActivationOperation operation)
        {
            try
            {
                int callResult = operation.GetActivateResult(out Result, out Client);
                if (callResult < 0) Result = callResult;
            }
            catch (Exception error) { Result = Marshal.GetHRForException(error); }
            finally { Completed.Set(); }
            return 0;
        }
    }

    [ComImport, Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IAudioClient
    {
        void Initialize(int mode, uint flags, long duration, long periodicity, ref WaveFormat format, IntPtr session);
        void GetBufferSize(out uint frames);
        void GetStreamLatency(out long latency);
        void GetCurrentPadding(out uint frames);
        void IsFormatSupported(int mode, IntPtr format, out IntPtr closest);
        void GetMixFormat(out IntPtr format);
        void GetDevicePeriod(out long standard, out long minimum);
        void Start();
        void Stop();
        void Reset();
        void SetEventHandle(IntPtr handle);
        void GetService(ref Guid id, [MarshalAs(UnmanagedType.IUnknown)] out object service);
    }

    [ComImport, Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IAudioCaptureClient
    {
        void GetBuffer(out IntPtr data, out uint frames, out uint flags, out ulong device, out ulong clock);
        void ReleaseBuffer(uint frames);
        void GetNextPacketSize(out uint frames);
    }

    [DllImport("Mmdevapi.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int ActivateAudioInterfaceAsync(string path, ref Guid id, ref PropertyVariant parameters,
        IActivationHandler callback, out IActivationOperation operation);

    private static IAudioClient Open(int pid)
    {
        var settings = new ActivationParameters { Type = 1, ProcessId = pid, Mode = 0 };
        int size = Marshal.SizeOf(settings);
        IntPtr data = Marshal.AllocCoTaskMem(size);
        try
        {
            Marshal.StructureToPtr(settings, data, false);
            var callback = new ActivationHandler();
            IActivationOperation operation;
            var variant = new PropertyVariant { Type = 65, Size = size, Data = data };
            var id = typeof(IAudioClient).GUID;
            int activationResult = ActivateAudioInterfaceAsync(
                "VAD\\Process_Loopback", ref id, ref variant, callback, out operation);
            if (activationResult < 0)
                throw new COMException("WASAPI could not start process loopback activation", activationResult);
            if (!callback.Completed.WaitOne(4000)) throw new TimeoutException("WASAPI activation timed out");
            GC.KeepAlive(operation);
            callback.Completed.Dispose();
            if (callback.Result < 0)
                throw new COMException("WASAPI could not activate the requested process", callback.Result);
            return (IAudioClient)callback.Client;
        }
        finally { Marshal.FreeCoTaskMem(data); }
    }

    [MTAThread]
    private static int Main(string[] args)
    {
        try
        {
            int pid = Int32.Parse(args[0]);
            using (Process target = Process.GetProcessById(pid))
            using (Stream stdout = Console.OpenStandardOutput())
            using (var packetReady = new AutoResetEvent(false))
            {
                var client = Open(pid);
                var format = new WaveFormat { Tag = 1, Channels = 1, SamplesPerSecond = 16000,
                    BytesPerSecond = 32000, BlockAlignment = 2, BitsPerSample = 16 };
                const uint loopbackWithConversion = 0x80060000;
                client.Initialize(0, loopbackWithConversion, 0, 0, ref format, IntPtr.Zero);
                var id = typeof(IAudioCaptureClient).GUID;
                object service;
                client.GetService(ref id, out service);
                var capture = (IAudioCaptureClient)service;
                client.SetEventHandle(packetReady.SafeWaitHandle.DangerousGetHandle());
                client.Start();
                try
                {
                    stdout.WriteByte(1);
                    stdout.Flush();
                    while (!target.HasExited)
                    {
                        packetReady.WaitOne(100);
                        uint next;
                        while (true)
                        {
                            capture.GetNextPacketSize(out next);
                            if (next == 0) break;
                            IntPtr data;
                            uint frames, flags;
                            ulong device, clock;
                            capture.GetBuffer(out data, out frames, out flags, out device, out clock);
                            if (frames == 0) break;
                            try
                            {
                                var pcm = new byte[checked((int)frames * 2)];
                                if ((flags & 2) == 0) Marshal.Copy(data, pcm, 0, pcm.Length);
                                stdout.Write(pcm, 0, pcm.Length);
                            }
                            finally { capture.ReleaseBuffer(frames); }
                        }
                        stdout.Flush();
                    }
                }
                finally { client.Stop(); }
            }
            return 0;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine("0x{0:X8} {1}", Marshal.GetHRForException(error), error.Message);
            return 1;
        }
    }
}
