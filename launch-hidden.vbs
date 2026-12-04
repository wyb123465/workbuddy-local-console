Option Explicit
Dim shell, fso, root, python, entry, action, service, openPage, folder, candidate, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
python = ""
For Each folder In Split(shell.ExpandEnvironmentStrings("%PATH%"), ";")
    folder = Replace(Trim(folder), """", "")
    If Len(folder) > 0 Then
        candidate = fso.BuildPath(folder, "pythonw.exe")
        If fso.FileExists(candidate) Then
            python = candidate
            Exit For
        End If
    End If
Next
If python = "" Then
    MsgBox "Python (pythonw.exe) was not found in PATH.", vbExclamation, "WorkBuddy"
    WScript.Quit 1
End If
action = "start"
service = "all"
openPage = ""
If WScript.Arguments.Count > 0 Then action = WScript.Arguments(0)
If WScript.Arguments.Count > 1 Then service = WScript.Arguments(1)
If WScript.Arguments.Count > 2 Then openPage = " --open"
If action <> "start" And action <> "stop" And action <> "restart" Then WScript.Quit 1
If service <> "all" And service <> "dashboard" And service <> "gateway" And service <> "scheduler" Then WScript.Quit 1
entry = fso.BuildPath(root, "service_manager.py")
shell.CurrentDirectory = root
command = """" & python & """ """ & entry & """ --action " & action & " --service " & service & openPage
shell.Run command, 0, False
