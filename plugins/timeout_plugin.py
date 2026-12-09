"""故障隔离测试用：故意睡超时。"""
import time

def evaluate(inputs, outputs, references, context):
    time.sleep(3600)
    return {
        "plugin_id": "timeout",
        "plugin_version": "1.0",
        "input_schema_version": "1.3.1",
        "metrics": {},
        "diagnostics": [],
        "errors": [],
    }

timeout = evaluate
