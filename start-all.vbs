Option Explicit
Dim shell, fso, entry
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
entry = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "launch-hidden.vbs")
shell.Run "wscript.exe """ & entry & """ start all open", 0, False
