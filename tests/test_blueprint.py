import tempfile
import unittest
from pathlib import Path
from PIL import Image
from watchface.blueprint import *
from watchface.packer import validate_package, unpack_watchface_payload, REALTEK_HEADER_SIZE
from watchface.dynamic import render_dynamic_composite

class BlueprintTests(unittest.TestCase):
    def test_from_dict_ignores_unknown_keys_and_normalizes_background_alias(self):
        raw={"schema_version":1,"id":"x","label":"ignored","background":{"type":"solid","primary_color":"#123456","comment":"ok"},"shapes":[{"kind":"rect","x0":1,"notes":"ok"}],"widgets":[{"role":"hour_tens","x":0,"y":0,"w":10,"h":20,"id":"widget"}]}
        bp=WatchfaceBlueprint.from_dict(raw)
        self.assertEqual(bp.background.color_top,"#123456")
        self.assertEqual(bp.shapes[0].x0,1)
        self.assertEqual(bp.widgets[0].role,"hour_tens")
        self.assertEqual(validate_blueprint(bp),[])
        raw["background"]["primary_color"]="not-a-color"
        self.assertEqual(WatchfaceBlueprint.from_dict(raw).background.color_top,"#000000")

    def test_round_trip(self):
        bp=WatchfaceBlueprint(widgets=(WidgetSpec('hour_tens',0,0,10,20),))
        self.assertEqual(WatchfaceBlueprint.from_json(bp.to_json()),bp)
    def test_compile(self):
        roles=[('hour_tens',0),('hour_units',11),('colon_blink',22),('minute_tens',33),('minute_units',44),('weekday',0),('day',40),('month',62),('battery',0),('heart_rate',40),('steps',80)]
        ws=tuple(WidgetSpec(r,x,y,10,20,font_size=14) for (r,x),(y) in zip(roles,[0,0,0,0,0,30,30,30,60,60,60]))
        pkg=compile_blueprint(WatchfaceBlueprint(widgets=ws))
        audit=validate_package(pkg,raise_on_unsafe=True)
        self.assertTrue(audit.valid); self.assertEqual(audit.warnings,()); self.assertEqual(len(pkg)%4,0)
        self.assertEqual(render_dynamic_composite(pkg).size,(240,284))
        elems=unpack_watchface_payload(pkg[REALTEK_HEADER_SIZE:]).elements
        self.assertTrue(any(e.shared_blob_index is not None for e in elems))
    def test_image_fit_and_darken(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'in.png'; Image.new('RGB',(20,40),'white').save(p)
            bp=WatchfaceBlueprint(background=BackgroundSpec(type='image',image_path=str(p),image_darken=.5),widgets=(WidgetSpec('hour_tens',0,0,10,20),))
            im=render_blueprint_background(bp); self.assertEqual(im.size,(240,284)); self.assertLess(im.getpixel((120,142))[0],255)
    def test_invalid_designs(self):
        cases=[(WatchfaceBlueprint(widgets=(WidgetSpec('hour_tens',0,0,20,20),WidgetSpec('hour_units',19,0,20,20))), 'overlaps'),(WatchfaceBlueprint(widgets=(WidgetSpec('steps',0,0,50,20),)), 'outside'),(WatchfaceBlueprint(background=BackgroundSpec(color_top='red'),widgets=(WidgetSpec('hour_tens',0,0,10,10),)), '#RRGGBB'),(WatchfaceBlueprint(widgets=(WidgetSpec('bad',0,0,10,10),)), 'invalid role'),(WatchfaceBlueprint(widgets=tuple(WidgetSpec('hour_tens',i*10,0,9,10) for i in range(15))), '1..14')]
        for bp,needle in cases:
            with self.subTest(needle=needle):
                with self.assertRaises(BlueprintValidationError) as cm: compile_blueprint(bp)
                self.assertIn(needle,' '.join(cm.exception.errors))

if __name__=='__main__': unittest.main()
