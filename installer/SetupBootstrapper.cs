using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Text;

class Program
{
    static string Quote(string value)
    {
        if (value.Length == 0) return "\"\"";
        if (value.IndexOfAny(new char[] { ' ', '\t', '"' }) < 0) return value;
        StringBuilder sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in value)
        {
            if (c == '\\') { backslashes++; sb.Append(c); continue; }
            if (c == '"') { sb.Append('\\', backslashes * 2 + 1); sb.Append('"'); backslashes = 0; continue; }
            backslashes = 0;
            sb.Append(c);
        }
        sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    static int Main(string[] args)
    {
        string dir = Path.Combine(Path.GetTempPath(), "RULiveVoiceSetup_" + DateTime.Now.ToString("yyyyMMddHHmmss"));
        try
        {
            Directory.CreateDirectory(dir);
            string zip = Path.Combine(dir, "files.zip");
            using (Stream resource = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"))
            {
                if (resource == null) throw new Exception("Embedded payload.zip not found");
                using (FileStream fs = File.Create(zip)) resource.CopyTo(fs);
            }
            ZipFile.ExtractToDirectory(zip, dir);
            File.Delete(zip);

            string cmd = Path.Combine(dir, "install.cmd");
            if (!File.Exists(cmd)) throw new Exception("install.cmd not found in payload");

            StringBuilder arguments = new StringBuilder();
            arguments.Append("/d /s /c \"\"").Append(cmd).Append('"');
            foreach (string arg in args) arguments.Append(' ').Append(Quote(arg));
            arguments.Append('"');

            ProcessStartInfo info = new ProcessStartInfo();
            info.FileName = Path.Combine(Environment.SystemDirectory, "cmd.exe");
            info.Arguments = arguments.ToString();
            info.WorkingDirectory = dir;
            info.UseShellExecute = false;
            Process p = Process.Start(info);
            p.WaitForExit();
            return p.ExitCode;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine("RU Live Voice installer error: " + ex.Message);
            if (Environment.GetEnvironmentVariable("RULIVE_NONINTERACTIVE") != "1")
            {
                Console.Error.WriteLine("Press Enter to close...");
                try { Console.ReadLine(); } catch { }
            }
            return 1;
        }
        finally
        {
            try { if (Directory.Exists(dir)) Directory.Delete(dir, true); } catch { }
        }
    }
}
