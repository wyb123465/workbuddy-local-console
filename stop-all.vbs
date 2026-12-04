Option Explicit
Dim shell, fso, entry
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
entry = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "launch-hidden.vbs")
shell.Run "wscript.exe """ & entry & """ stop all", 0, False
