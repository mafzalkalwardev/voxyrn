$code = @'
using System;
using System.Runtime.InteropServices;
public static class MMTest {
  [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
  class MMDeviceEnumeratorComObject {}
  [Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IMMDeviceEnumerator {
    int NotImpl1();
    [PreserveSig] int GetDefaultAudioEndpoint(int dataFlow, int role, out IntPtr ppDevice);
    [PreserveSig] int GetDevice([MarshalAs(UnmanagedType.LPWStr)] string id, out IntPtr ppDevice);
    int NotImpl3();
    int NotImpl4();
  }
  public static string Run() {
    var obj = new MMDeviceEnumeratorComObject();
    var en = (IMMDeviceEnumerator)obj;
    IntPtr p;
    int hr = en.GetDefaultAudioEndpoint(0, 0, out p);
    return "hr=" + hr + " ptr=" + p;
  }
}
'@
Add-Type -TypeDefinition $code -Language CSharp
[MMTest]::Run()
