"""Validated declarative compiler for c63C2 WearPro watchfaces."""
from __future__ import annotations
import json, re
from dataclasses import fields
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from PIL import Image, ImageDraw, ImageOps
from watchface.design import load_font
from watchface.dynamic import render_digit_sheet, render_weekday_sheet, render_dynamic_composite
from watchface.packer import *

ROLES = {
    "hour_tens": (ELEM_HOUR_TENS, 1, 10), "hour_units": (ELEM_HOUR_UNITS, 1, 10),
    "minute_tens": (ELEM_MINUTE_TENS, 1, 10), "minute_units": (ELEM_MINUTE_UNITS, 1, 10),
    "colon_blink": (ELEM_COLON_BLINK, 1, 2), "second_tens": (ELEM_SECOND_TENS, 1, 10),
    "second_units": (ELEM_SECOND_UNITS, 1, 10), "battery": (ELEM_BATTERY, 3, 10),
    "weekday": (ELEM_WEEKDAY, 1, 7), "day": (ELEM_DAY, 2, 10), "month": (ELEM_MONTH, 2, 10),
    "heart_rate": (ELEM_HEART_RATE, 3, 11), "steps": (ELEM_STEPS, 5, 11),
}
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")

def _known_fields(cls, data):
    if not isinstance(data, dict):
        raise TypeError(f"{cls.__name__} must be an object")
    names = {item.name for item in fields(cls)}
    return {key: value for key, value in data.items() if key in names}

@dataclass(frozen=True)
class BackgroundSpec:
    type: str = "solid"; color_top: str = "#000000"; color_bottom: str = "#000000"; grid_color: str = "#0D1A22"; grid_step: int = 16; image_path: str|None = None; image_darken: float = .45; brackets_color: str|None = "#0096A8"
    def to_dict(self): return vars(self)
    @classmethod
    def from_dict(cls,d):
        values = _known_fields(cls, d)
        if "color_top" not in values:
            alias = d.get("primary_color", d.get("color"))
            if isinstance(alias, str) and _HEX.fullmatch(alias): values["color_top"] = alias
        return cls(**values)

@dataclass(frozen=True)
class ShapeSpec:
    kind: str; x0:int=0; y0:int=0; x1:int=0; y1:int=0; color:str="#00E5FF"; fill:str|None=None; border:str|None=None; width:int=1; radius:int=6; chamfer:int=8; text:str=""; font_size:int=10; font_weight:str="bold"; icon_name:str=""; segments:int=10; lit_segments:int=0
    def to_dict(self): return vars(self)
    @classmethod
    def from_dict(cls,d): return cls(**_known_fields(cls, d))

@dataclass(frozen=True)
class WidgetSpec:
    role:str; x:int; y:int; w:int; h:int; font_size:int=20; font_weight:str="bold"; color:str="#F4F8FF"; outline_color:str|None=None; fill_color:str|None=None; colon_style:str="square"; locale:str="pt"
    def to_dict(self): return vars(self)
    @classmethod
    def from_dict(cls,d): return cls(**_known_fields(cls, d))

@dataclass(frozen=True)
class WatchfaceBlueprint:
    schema_version:int=1; name:str="Custom Design"; description:str=""; background:BackgroundSpec=field(default_factory=BackgroundSpec); shapes:tuple[ShapeSpec,...]=(); widgets:tuple[WidgetSpec,...]=()
    def to_dict(self): return {"schema_version":self.schema_version,"name":self.name,"description":self.description,"background":self.background.to_dict(),"shapes":[s.to_dict() for s in self.shapes],"widgets":[w.to_dict() for w in self.widgets]}
    @classmethod
    def from_dict(cls,d):
        values = _known_fields(cls, d)
        return cls(values.get('schema_version',1),values.get('name','Custom Design'),values.get('description',''),BackgroundSpec.from_dict(values.get('background',{})),tuple(ShapeSpec.from_dict(x) for x in values.get('shapes',[])),tuple(WidgetSpec.from_dict(x) for x in values.get('widgets',[])))
    def to_json(self): return json.dumps(self.to_dict(), sort_keys=True, indent=2)
    @classmethod
    def from_json(cls,text): return cls.from_dict(json.loads(text))

class BlueprintValidationError(ValueError):
    def __init__(self, errors): self.errors=tuple(errors); super().__init__('; '.join(self.errors))

def compute_widget_boxes(bp):
    out=[]
    for w in bp.widgets:
        mult=ROLES.get(w.role,(0,1,0))[1]
        out.append((w.role,w.x,w.y,w.x+w.w*mult,w.y+w.h))
    return out

def validate_blueprint(bp):
    e=[]
    if bp.schema_version!=1:e.append('schema_version must be 1')
    if not 1<=len(bp.widgets)<=14:e.append('widgets must contain 1..14 entries')
    colors=[('background.color_top',bp.background.color_top),('background.color_bottom',bp.background.color_bottom),('background.grid_color',bp.background.grid_color)]
    if bp.background.brackets_color is not None: colors.append(('background.brackets_color',bp.background.brackets_color))
    for i,s in enumerate(bp.shapes):
        for k in ('color','fill','border'):
            v=getattr(s,k)
            if v is not None:colors.append((f'shapes[{i}].{k}',v))
    for i,w in enumerate(bp.widgets):
        for k in ('color','outline_color','fill_color'):
            v=getattr(w,k)
            if v is not None:colors.append((f'widgets[{i}].{k}',v))
    for n,c in colors:
        if not _HEX.fullmatch(c):e.append(f"{n} must be #RRGGBB")
    b=bp.background
    if b.type not in ('solid','gradient','grid','image'):e.append('background.type must be solid, gradient, grid, or image')
    if b.grid_step<=0:e.append('background.grid_step must be positive')
    if not 0<=b.image_darken<=.9:e.append('background.image_darken must be in 0..0.9')
    boxes=compute_widget_boxes(bp)
    for w,box in zip(bp.widgets,boxes):
        role,x0,y0,x1,y1=box
        if w.role not in ROLES:e.append(f"widget '{w.role}' has invalid role")
        if w.w<=0 or w.h<=0:e.append(f"widget '{w.role}' dimensions must be positive")
        if x0<0 or y0<0 or x1>240 or y1>284:e.append(f"widget '{role}' ({x0},{y0},{x1},{y1}) is outside 240x284")
        if w.role=='weekday' and w.locale not in ('pt','en'):e.append(f"widget '{role}' locale must be pt or en")
        if w.role=='colon_blink' and w.colon_style not in ('square','round'):e.append("colon_style must be square or round")
    for i,a in enumerate(boxes):
        for c in boxes[i+1:]:
            if a[1]<c[3] and c[1]<a[3] and a[2]<c[4] and c[2]<a[4]:e.append(f"widget '{a[0]}' ({a[1]},{a[2]},{a[3]},{a[4]}) overlaps '{c[0]}' ({c[1]},{c[2]},{c[3]},{c[4]})")
    return e

def render_blueprint_background(bp):
    b=bp.background
    if b.type=='image':
        if not b.image_path: raise ValueError('image background requires image_path')
        im=ImageOps.fit(Image.open(b.image_path).convert('RGB'),(240,284))
        if b.image_darken: im=Image.blend(im,Image.new('RGB',im.size,'black'),b.image_darken)
    else:
        im=Image.new('RGB',(240,284)); p=im.load(); top=tuple(bytes.fromhex(b.color_top[1:])); bot=tuple(bytes.fromhex(b.color_bottom[1:]))
        for y in range(284):
            t=y/283 if b.type=='gradient' else 0
            c=tuple(round(top[i]*(1-t)+bot[i]*t) for i in range(3))
            for x in range(240):p[x,y]=c
        if b.type=='grid':
            d=ImageDraw.Draw(im); col=b.grid_color
            for x in range(0,240,b.grid_step):d.line((x,0,x,283),fill=col)
            for y in range(0,284,b.grid_step):d.line((0,y,239,y),fill=col)
    d=ImageDraw.Draw(im)
    if b.brackets_color:
        c=b.brackets_color
        for x,y,sx,sy in ((6,6,1,1),(233,6,-1,1),(6,277,1,-1),(233,277,-1,-1)):
            d.line((x,y,x+sx*12,y),fill=c,width=2);d.line((x,y,x,y+sy*12),fill=c,width=2)
    for s in bp.shapes:
        xy=(s.x0,s.y0,s.x1,s.y1); fill=s.fill; outline=s.border or s.color
        if s.kind=='line':d.line(xy,fill=s.color,width=s.width)
        elif s.kind=='circle':d.ellipse(xy,fill=fill,outline=outline,width=s.width)
        elif s.kind in ('rect','rounded_rect','chamfer_card'): (d.rounded_rectangle(xy,radius=s.radius,fill=fill,outline=outline,width=s.width) if s.kind=='rounded_rect' else d.rectangle(xy,fill=fill,outline=outline,width=s.width))
        elif s.kind=='text':d.text((s.x0,s.y0),s.text,font=load_font(s.font_weight,s.font_size),fill=s.color)
    return im

def compile_blueprint(bp, *, sample_dt=datetime(2026,12,15,9,5,12), sample_battery=85, sample_hr=72, sample_steps=6420):
    errors=validate_blueprint(bp)
    if errors:raise BlueprintValidationError(errors)
    bg=render_blueprint_background(bp); elems=[]; bgraw=image_to_rgb565_be(bg)[2]
    elems.append(WatchfaceElement(ELEM_STATIC,0,0,240,284,bgraw))
    cache={}; shared_elements={}
    for w in bp.widgets:
        typ,mult,frames=ROLES[w.role]; rgb=tuple(bytes.fromhex(w.color[1:])); fill=tuple(bytes.fromhex(w.fill_color[1:])) if w.fill_color else None
        key=(w.w,w.h,w.font_size,w.font_weight,w.color,w.outline_color,w.fill_color,typ in (ELEM_HEART_RATE,ELEM_STEPS))
        if w.role=='weekday': sheet=render_weekday_sheet(w.w,w.h, ('SEG','TER','QUA','QUI','SEX','SAB','DOM') if w.locale=='pt' else ('MON','TUE','WED','THU','FRI','SAT','SUN'),font_size=w.font_size,color=rgb)
        elif typ==ELEM_COLON_BLINK:
            sheet=Image.new('RGB',(w.w,w.h*2),'black');dd=ImageDraw.Draw(sheet);r=max(1,w.w//5)
            for frame in range(2):
                if frame==0:
                    for yy in (.32,.68): dd.ellipse((w.w//2-r, int(w.h*yy)-r,w.w//2+r,int(w.h*yy)+r),fill=rgb) if w.colon_style=='round' else dd.rectangle((w.w//2-r,int(w.h*yy)-r,w.w//2+r,int(w.h*yy)+r),fill=rgb)
        else:
            sheet=cache.get(key)
            if sheet is None: sheet=render_digit_sheet(w.w,w.h,w.font_size,rgb,include_dash=typ in (ELEM_HEART_RATE,ELEM_STEPS),fill_color=fill);cache[key]=sheet
        raw=image_to_rgb565_be(sheet)[2]
        shared=shared_elements.get(key) if w.role not in ('weekday','colon_blink') else None
        index=len(elems)
        elems.append(WatchfaceElement(typ,w.x,w.y,w.w,w.h,raw,frame_count=frames,shared_blob_index=shared))
        if shared is None and w.role not in ('weekday','colon_blink'): shared_elements[key]=index
    preview=bg.resize((168,200)); elems.append(WatchfaceElement(ELEM_PREVIEW,0,0,168,200,image_to_rgb565_be(preview)[2]))
    pkg=pack_watchface_image(elems,ic_type=ALLOWED_IC_TYPE,image_id=ALLOWED_IMAGE_ID); report=validate_package(pkg,raise_on_unsafe=True)
    if not report.valid or report.warnings:raise ValueError(f'compiled package audit failed: {report.errors} {report.warnings}')
    return pkg

BLUEPRINT_SCHEMA_DOC='JSON object: schema_version=1, background (solid/gradient/grid/image), shapes array, widgets array (1..14 non-overlapping verified roles with x,y,w,h). Colors use #RRGGBB; widget boxes include all displayed digits and must fit 240x284.'
