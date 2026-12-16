; Hooks into Tauri's NSIS installer (tauri.windows.conf.json, bundle.windows.nsis.installerHooks).
;
; The app keeps its Python environment outside the app's data folders, in a short root
; (%LOCALAPPDATA%\Mn: venv and uv's Python; src-tauri/src/procs.rs `install_root`), because torch's
; wheels hold paths close to MAX_PATH. Tauri's uninstaller deletes the app's data folders only when
; "Delete the application data" is ticked (unticked by default, never during an update); this
; removes that environment too in the same case. Meetings and settings are kept otherwise.

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
    RMDir /r "$LOCALAPPDATA\Mn"
  ${EndIf}
!macroend
