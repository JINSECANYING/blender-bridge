"""Demo: connect to Blender Bridge and query scene info."""
import sys
sys.path.insert(0, "../client")
from bridge_client import BlenderBridge

bridge = BlenderBridge()

print("Blender:", bridge.ping())
print("Objects:", bridge.eval("len(bpy.data.objects)"))
print("Scene:", bridge.eval("bpy.context.scene.name"))
print("Frame:", bridge.eval("bpy.context.scene.frame_current"))

r = bridge.exec("""
import bpy
for o in list(bpy.data.objects)[:5]:
    print(o.name, o.type)
""")
print("--- objects ---")
print(r["stdout"])
