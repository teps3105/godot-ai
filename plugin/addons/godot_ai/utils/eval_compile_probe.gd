@tool
extends RefCounted

## Compiles game_eval caller code in the editor process and reports why it
## failed, with the caller's own line numbers.
##
## GDScript.reload() only answers with an error code. The parse errors
## themselves go to the engine's error output: they reach the editor's Output
## panel, not the MCP caller. A Logger registered for the duration of the
## reload() sees the same output, so the EVAL_COMPILE_ERROR reply can carry it.
##
## No `class_name` on purpose, same as eval_script.gd: this must not depend on
## the global-class cache being warm.

const EvalScript := preload("res://addons/godot_ai/utils/eval_script.gd")

## GDScript::reload reports each parse error through the engine's error output
## under its own name, with the file it is reloading. That is the probe wrapper
## for the caller's code. A script the caller's code depends on reports through
## its own reload, under its own file.
const RELOAD_ERROR_CALLER := "GDScript::reload"
## What the engine calls the wrapper. A script created in memory is named after
## its instance id when GDScript is constructed; an engine that leaves the path
## empty reports it as PATHLESS_FILE instead. Either names the wrapper here,
## and no dependency can share the name: one made in memory has its own id.
const IN_MEMORY_FILE := "gdscript://%d.gd"
const PATHLESS_FILE := "built-in"


## Logger virtuals may be called from any thread, so the list is guarded.
class ErrorTap:
	extends Logger
	var entries: Array[Dictionary] = []
	var _lock := Mutex.new()

	func _log_error(
		function: String,
		file: String,
		line: int,
		code: String,
		rationale: String,
		_editor_notify: bool,
		_error_type: int,
		_script_backtraces: Array,
	) -> void:
		_lock.lock()
		entries.append({
			"function": function,
			"file": file,
			"line": line,
			"message": rationale if not rationale.is_empty() else code,
		})
		_lock.unlock()


## Compile `code` exactly as the game will see it. Returns `{"ok": true}` when
## it compiles, else `{"ok": false, "errors": [...]}` with one
## "<caller line>: <engine message>" per parse error in the caller's code.
## An error in a script the caller's code depends on is reported as
## "<file>:<line>: <engine message>" instead. `errors` is empty only when the
## engine failed the reload without printing a reason.
## `run_fn` only names the wrapper function: parse results don't depend on it,
## and the game compiles its own per-eval wrapper anyway.
static func compile(code: String, run_fn: String) -> Dictionary:
	var probe := GDScript.new()
	probe.source_code = EvalScript._build_eval_script_source(run_fn, code)
	var tap := ErrorTap.new()
	OS.add_logger(tap)
	var result: int = probe.reload()
	OS.remove_logger(tap)
	return _report(result, tap.entries, _wrapper_files(probe))


static func _wrapper_files(probe: GDScript) -> PackedStringArray:
	return PackedStringArray([IN_MEMORY_FILE % probe.get_instance_id(), PATHLESS_FILE])


## Keep only what a reload reported, once each. The wrapper's errors have
## their line numbers shifted back to the caller's code; a dependency's keep
## the engine's file and line, which no shift maps to the caller's code.
static func _report(result: int, entries: Array[Dictionary], wrapper_files: PackedStringArray) -> Dictionary:
	if result == OK:
		return {"ok": true}
	var errors := PackedStringArray()
	for entry in entries:
		if entry["function"] != RELOAD_ERROR_CALLER:
			continue
		var text: String
		if wrapper_files.has(entry["file"]):
			var caller_line := int(entry["line"]) - EvalScript.CALLER_FIRST_LINE + 1
			text = "line %d: %s" % [caller_line, entry["message"]]
		else:
			text = "%s:%d: %s" % [entry["file"], int(entry["line"]), entry["message"]]
		if not errors.has(text):
			errors.append(text)
	return {"ok": false, "errors": errors}
