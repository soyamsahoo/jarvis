Set WshShell = CreateObject("WScript.Shell")
WshShell.Environment("PROCESS").Item("PLAYWRIGHT_BROWSERS_PATH") = "D:\pw-browsers"
WshShell.Environment("PROCESS").Item("PYTHONUTF8") = "1"
WshShell.CurrentDirectory = "D:\Mark-LVII-main"
WshShell.Run """D:\venvs\jarvis-py311\Scripts\pythonw.exe"" ""D:\Mark-LVII-main\main.py""", 0, False
