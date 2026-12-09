"""故障隔离测试用：故意崩溃。"""

def evaluate(inputs, outputs, references, context):
    raise RuntimeError("intentional_plugin_crash_for_isolation_test")

crash = evaluate
