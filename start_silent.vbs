Set fso = CreateObject("Scripting.FileSystemObject")
strScriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = strScriptDir

pythonwPath = strScriptDir & "\runtime\pythonw.exe"
If Not fso.FileExists(pythonwPath) Then
    pythonwPath = strScriptDir & "\.venv\Scripts\pythonw.exe"
End If
If Not fso.FileExists(pythonwPath) Then
    pythonwPath = "pythonw.exe"
End If

appScriptPath = strScriptDir & "\scripts\app_browser.py"

' Run windowless python with SW_HIDE (0) so zero console window appears
WshShell.Run Chr(34) & pythonwPath & Chr(34) & " " & Chr(34) & appScriptPath & Chr(34), 0, False
Set WshShell = Nothing
Set fso = Nothing
