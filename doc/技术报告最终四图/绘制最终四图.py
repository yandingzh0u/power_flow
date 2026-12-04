"""Report figures adapted from slides 13, 14, 16 and 18 of the August deck.

The first three figures and the scientific chart are editable PowerPoint
objects. Only the two original PV / storage pictograms are raster assets.
The source report and source slide deck are never overwritten.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.chart.data import XyChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION, XL_MARKER_STYLE, XL_TICK_MARK
from pptx.enum.dml import MSO_LINE_DASH_STYLE
from pptx.enum.shapes import MSO_AUTO_SHAPE_TYPE as SH, MSO_CONNECTOR
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Mm, Pt

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FONT = "Noto Sans CJK SC"
W, H = 146, 104
C = dict(ink="293241", muted="617080", line="68747D", border="C4CDD5",
         blue="1A5DA8", blue_fill="F1F6FC", green="4D9034", green_fill="F3F8EF",
         orange="D87B20", orange_fill="FFF6EC", purple="7940B1", purple_fill="F7F2FC",
         teal="007B78", red="C64243", white="FFFFFF", gray_fill="F8FAFC",
         grid="DFE5EB")


def rgb(c):
    return RGBColor.from_string(C.get(c, c))


def stroke(sh, color="line", width=.7, dash=False):
    sh.line.color.rgb = rgb(color)
    sh.line.width = Pt(width)
    if dash:
        sh.line.dash_style = MSO_LINE_DASH_STYLE.DASH
    sppr = sh._element.spPr
    for old in list(sppr):
        if etree.QName(old).localname in {"effectLst", "effectDag"}:
            sppr.remove(old)
    sppr.append(OxmlElement("a:effectLst"))
    sty = sh._element.find("{http://schemas.openxmlformats.org/presentationml/2006/main}style")
    if sty is not None:
        ref = sty.find("{http://schemas.openxmlformats.org/drawingml/2006/main}effectRef")
        if ref is not None:
            ref.set("idx", "0")


def box(s, x, y, w, h, fill="white", edge="border", dash=False, radius=.08, width=.6):
    p = s.shapes.add_shape(SH.ROUNDED_RECTANGLE if radius else SH.RECTANGLE,
                           Mm(x), Mm(y), Mm(w), Mm(h))
    if radius:
        p.adjustments[0] = radius
    if fill:
        p.fill.solid()
        p.fill.fore_color.rgb = rgb(fill)
    else:
        p.fill.background()
    stroke(p, edge, width, dash)
    return p


def txt(s, val, x, y, w, h, size=9, color="ink", bold=False, align="center", font=FONT):
    p = s.shapes.add_textbox(Mm(x), Mm(y), Mm(w), Mm(h))
    tf = p.text_frame
    tf.clear()
    tf.margin_left = tf.margin_right = Mm(.05)
    tf.margin_top = tf.margin_bottom = Mm(.02)
    tf.auto_size = MSO_AUTO_SIZE.NONE
    tf.word_wrap = False
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    for i, line in enumerate(val.split("\n")):
        para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        para.alignment = dict(center=PP_ALIGN.CENTER, left=PP_ALIGN.LEFT, right=PP_ALIGN.RIGHT)[align]
        para.space_after = para.space_before = Pt(0)
        para.line_spacing = 1.0
        run = para.add_run()
        run.text = line
        run.font.name = font
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = rgb(color)
        ea = OxmlElement("a:ea")
        ea.set("typeface", FONT)
        run._r.get_or_add_rPr().append(ea)
    return p


def math(s, parts, x, y, w, h, size=12, color="ink"):
    p = txt(s, "", x, y, w, h)
    para = p.text_frame.paragraphs[0]
    for item in parts:
        sub = isinstance(item, tuple)
        run = para.add_run()
        run.text = item[0] if sub else item
        run.font.name = "Times New Roman"
        run.font.size = Pt(size*.72 if sub else size)
        run.font.color.rgb = rgb(color)
        run.font.italic = True
        if sub:
            run._r.get_or_add_rPr().set("baseline", "-23000")
    return p


def line(s, a, b, color="line", width=.7, dash=False, arrow=False):
    sh = s.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Mm(a[0]), Mm(a[1]), Mm(b[0]), Mm(b[1]))
    stroke(sh, color, width, dash)
    if arrow:
        end = OxmlElement("a:tailEnd")
        end.set("type", "triangle")
        end.set("w", "sm")
        end.set("len", "sm")
        sh.line._get_or_add_ln().append(end)
    return sh


def route(s, points, color="line", width=.7, arrow=True, dash=False):
    for i, (a, b) in enumerate(zip(points, points[1:])):
        line(s, a, b, color, width, dash, arrow and i == len(points)-2)


def circ(s, x, y, d=3.5, fill="white", edge="line", width=.7, label=None, size=7, color="ink"):
    p = s.shapes.add_shape(SH.OVAL, Mm(x-d/2), Mm(y-d/2), Mm(d), Mm(d))
    if fill:
        p.fill.solid()
        p.fill.fore_color.rgb = rgb(fill)
    else:
        p.fill.background()
    stroke(p, edge, width)
    if label is not None:
        txt(s, str(label), x-d/2, y-d/2-.02, d, d, size=size, color=color)
    return p


def notes(s, val):
    s.notes_slide.notes_text_frame.text = val


def panel(s, x, y, w, h, title, num):
    box(s, x, y, w, h, radius=.09)
    circ(s, x+5.8, y+5.2, 3.8, "blue", "blue", label=num, size=7.6, color="white")
    txt(s, title, x+9.3, y+1.9, w-13, 6.5, size=10, color="blue", bold=True)


P11 = {1:(.08,.05),2:(.40,0),3:(.76,.06),4:(0,.47),5:(.28,.40),6:(.57,.41),
       7:(.95,.43),8:(.08,.90),9:(.40,.85),10:(.72,.90),11:(.98,.90)}
E11 = [(1,2),(2,3),(1,4),(1,5),(2,5),(2,6),(3,6),(3,7),(4,5),(4,8),
       (5,6),(5,9),(6,7),(6,9),(6,10),(7,11),(8,9),(9,10),(10,11)]
G8 = dict(a=[1,2], b=[3], c=[4,5], d=[6], e=[7], f=[8,9], g=[10], h=[11])
G6 = dict(A=["a","b"], B=["c"], C=["d"], D=["e"], E=["f"], F=["g","h"])
P8 = dict(a=(.16,.03),b=(.75,.06),c=(.09,.48),d=(.49,.42),e=(.94,.44),
          f=(.14,.90),g=(.63,.90),h=(.98,.90))
P6 = dict(A=(.32,.04),B=(.07,.47),C=(.47,.42),D=(.94,.43),E=(.12,.90),F=(.73,.88))


def contracted(edges, groups):
    inv = {n:g for g, ns in groups.items() for n in ns}
    return sorted({tuple(sorted((inv[a], inv[b]))) for a,b in edges if inv[a] != inv[b]})


E8 = contracted(E11,G8)
E6 = contracted(E8,G6)


def graph(s, pos, edges, x, y, w, h, d=3.6, labels=True, partitions=None, weighted=False, cuts=False):
    xy = {k:(x+a*w, y+b*h) for k,(a,b) in pos.items()}
    for i, (a,b) in enumerate(edges):
        cut = cuts and partitions[a] != partitions[b]
        line(s, xy[a], xy[b], "red" if cut else "line",
             .65 if cut else [0.65,1.3,.8,1.6,.65][i%5] if weighted else .65,
             dash=cut)
    for i,(k,(xx,yy)) in enumerate(xy.items()):
        color = partitions[k] if partitions else "line"
        dd = d * ([.92,1.16,1.0,1.05,1.15,1.24,.99,.91,1.0,.95,.86][i%11] if weighted else 1)
        circ(s, xx, yy, dd, (color+"_fill") if partitions else "white", color,
             .75, k if labels else None, size=6.8 if labels and d>=3 else 5.4, color=color if partitions else "ink")
    return xy


def figure_partition(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    panel(s,2.5,2.5,68,46,"加权图构建",1)
    panel(s,75.5,2.5,68,46,"多级缩约",2)
    panel(s,2.5,53,68,48.5,"粗图划分",3)
    panel(s,75.5,53,68,48.5,"投影优化与连通校核",4)

    graph(s,P11,E11,9.0,16.5,52,22.5,d=3.7,weighted=True)
    circ(s,10,44,2.4,edge="line")
    txt(s,"计算权重",13,41.8,20,4.5,size=7.6,align="left")
    line(s,(39,44),(45,44),width=1.5)
    txt(s,"电气耦合",47,41.8,20,4.5,size=7.6,align="left")

    # Paired nodes are aggregated before the next coarse graph is formed.
    for x,y,w,h in [(79,14.8,8.7,5),(78,24.5,8.9,5.5),(79,34,8.7,5)]:
        box(s,x,y,w,h,fill="blue_fill",edge="blue",dash=True,radius=.03,width=.45)
    for x,y,w,h in [(104.5,15.4,12.4,5.2),(111.3,34.1,8.9,4.9)]:
        box(s,x,y,w,h,fill="blue_fill",edge="blue",dash=True,radius=.03,width=.45)
    graph(s,P11,E11,80,17.1,14.8,21.1,d=1.5,labels=False)
    graph(s,P8,E8,104,17.1,14.8,21.1,d=2.6)
    graph(s,P6,E6,127.5,17.1,13,21.1,d=2.9)
    for xx in [97,121]:
        line(s,(xx,27),(xx+4.2,27),color="blue",width=1.2,arrow=True)
    for xx,t in [(77.8,"11 节点"),(102,"8 节点"),(125.5,"6 节点")]:
        txt(s,t,xx,41,18,4.7,size=7.6)

    # Connected partitions, matching the label propagation in panel four.
    coarse_part = dict(A="blue", B="green", C="purple", D="purple", E="orange", F="purple")
    box(s,18.4,67.3,8.8,7.9,"blue_fill","blue",True,.12,width=.55)
    box(s,8.5,78,8.4,8.3,"green_fill","green",True,.12,width=.55)
    box(s,10.1,88.5,8.4,8.1,"orange_fill","orange",True,.12,width=.55)
    box(s,23.1,77.1,22.4,18.8,"purple_fill","purple",True,.08,width=.55)
    graph(s,P6,E6,10,71,35,24,d=3.6,partitions=coarse_part,cuts=True)
    for yy,col,lab in [(69.6,"blue","P1"),(76.4,"green","P2"),(83.2,"orange","P3"),(90,"purple","P4")]:
        circ(s,53.2,yy+1.5,2.7,col+"_fill",col)
        txt(s,lab,56,yy-1.4,10,6,size=8.1,color=col)
    line(s,(13,98.4),(19,98.4),"red",.7,dash=True)
    txt(s,"跨区支路",21,96.3,38,4.2,size=7.8,color="muted",align="left")

    pp = {1:"blue",2:"blue",3:"blue",4:"green",5:"green",6:"purple",7:"purple",
          8:"orange",9:"orange",10:"purple",11:"purple"}
    box(s,82.1,67.2,43.6,7.3,"blue_fill","blue",True,.1,width=.55)
    box(s,78.8,77,22.9,8.7,"green_fill","green",True,.1,width=.55)
    box(s,82,88.3,26.2,8.1,"orange_fill","orange",True,.1,width=.55)
    box(s,108.4,76,31.7,20.4,"purple_fill","purple",True,.1,width=.55)
    graph(s,P11,E11,81.4,69.9,55.9,25.1,d=3.7,partitions=pp,cuts=True)
    txt(s,"投影标签 · 优化边界 · 校核连通",78,96.5,63,4.2,size=7.7,color="muted")
    notes(s,"图2-1 电气耦合加权分区与边界组织。视觉依据为原PPT第13页。"
          "示意图表示11→8→6的多级缩约与四个连通分区，不是实网规模或测量结果。"
          "边权来自归一化导纳，节点权来自dof*(degree+1)^2的雅可比计算量估计。"
          "当前实现对分区作连通分量校核；不宣称实施了小区迁移合并。微网保持独立子域。")


def bus(s,x,y1,y2,color):
    line(s,(x,y1),(x,y2),color,1.4)


def transformer(s,x1,x2,y):
    line(s,(x1,y),(x1+3.1,y),"ink",.8)
    line(s,(x2-3.1,y),(x2,y),"ink",.8)
    mid=(x1+x2)/2
    circ(s,mid-1,y,4.2,None,"ink",.8)
    circ(s,mid+1,y,4.2,None,"ink",.8)
    bus(s,mid-4.2,y-3,y+3,"ink")
    bus(s,mid+4.2,y-3,y+3,"ink")


def load(s,x,y,color="ink"):
    line(s,(x,y),(x,y+3.1),color,.8,arrow=True)


def generator(s,x,y):
    circ(s,x,y,5.4,"white","blue",.8)
    txt(s,"~",x-2.6,y-2.9,5.2,5.4,size=13,color="blue",font="Times New Roman")


def prepare_icons():
    path = HERE / "素材"
    path.mkdir(exist_ok=True)
    # Extract directly from the user's source presentation, so the result is
    # reproducible even after temporary review images have been removed.
    src=Presentation(ROOT/"课题1-推进会-任务2-20260806.pptx")
    img=next(sh.image for sh in src.slides[10].shapes if sh.shape_id == 346)
    import io
    base=Image.open(io.BytesIO(img.blob)).convert("RGBA")
    specs={"光伏":(345,84,432,178),"储能":(480,97,535,178)}
    out={}
    for key, rect in specs.items():
        crop=base.crop(rect)
        # Keep the original pictogram strokes; remove only the white backdrop.
        pix=crop.load()
        for y in range(crop.height):
            for x in range(crop.width):
                r,g,b,a=pix[x,y]
                if min(r,g,b)>240:
                    pix[x,y]=(r,g,b,0)
        out[key]=path/f"原PPT_{key}.png"
        crop.save(out[key])
    return out


def figure_schur(prs, icons):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    # Each physical domain continues into its own algebraic role in the SAME
    # card. The boundary collector is routed around these internal equations.
    box(s,3,10,33.8,51,"blue_fill","blue",radius=.065,width=.75)
    box(s,49.2,10,41.4,51,"green_fill","green",radius=.065,width=.75)
    box(s,103,10,40,51,"orange_fill","orange",radius=.065,width=.75)
    txt(s,"主网",5,11.4,29,5.6,size=10,color="blue",bold=True)
    txt(s,"配网",52,11.4,36,5.6,size=10,color="green",bold=True)
    txt(s,"微网",106,11.4,34,5.6,size=10,color="orange",bold=True)

    pts=[(10,23),(20,19.5),(29,23),(15,30.5),(27,31.8),(35.3,27.3)]
    for a,b in [(0,1),(1,2),(0,3),(1,3),(1,4),(2,4),(3,4),(2,5),(4,5)]:
        line(s,pts[a],pts[b],"blue",.8)
    for p in pts[:-1]:
        circ(s,*p,1.8,"white","blue",.75)
    line(s,(10,23),(10,32.8),"blue",.8)
    generator(s,10,35.5)
    line(s,(27,31.8),(27,33.5),"blue",.8)
    load(s,27,33.5,"blue")

    line(s,(50.7,27.3),(89.1,27.3),"green",1.25)
    for x in [60.5,75.3]:
        line(s,(x,21),(x,34.5),"green",.8)
        line(s,(x-3.4,21),(x+3.4,21),"green",1)
        circ(s,x,27.3,2,"green_fill","green",.75)
        circ(s,x,21,1.7,"green_fill","green",.75)
        load(s,x,34.5,"green")

    transformer(s,35.3,50.7,27.3)
    transformer(s,89.1,104.7,27.3)
    txt(s,"主—配",35.6,33.8,14.6,4.5,size=7.4,color="muted")
    txt(s,"配—微",89.8,33.8,14,4.5,size=7.4,color="muted")

    line(s,(104.7,27.3),(138.5,27.3),"orange",1.25)
    for x in [117,133]:
        circ(s,x,27.3,1.9,"orange_fill","orange",.75)
    s.shapes.add_picture(str(icons["光伏"]),Mm(112.8),Mm(17.6),width=Mm(8.6),height=Mm(9.3))
    s.shapes.add_picture(str(icons["储能"]),Mm(129.9),Mm(17.6),width=Mm(6.1),height=Mm(9.0))
    line(s,(117,26.6),(117,27.3),"orange",.8)
    line(s,(133,26.4),(133,27.3),"orange",.8)
    line(s,(121.5,27.3),(121.5,33),"orange",.8)
    circ(s,121.5,32.3,1.9,"orange_fill","orange",.75)
    load(s,121.5,33,"orange")

    # The electrical drawing and the local equations share a domain frame.
    for x1,x2,col in [(6,33.7,"blue"),(52.5,87.4,"green"),(107,139.7,"orange")]:
        line(s,(x1,40),(x2,40),col,.45)
    txt(s,"主网方程直接保留",5,42.2,29.8,6,size=8.8,color="blue",bold=True)
    txt(s,"与接口电压联合求解",5,50.1,29.8,6,size=8,color="blue")
    for x,w,col in [(52,36.4,"green"),(106,34,"orange")]:
        txt(s,"内部变量局部消元",x,42, w,5.4,size=8.8,color=col,bold=True)
        math(s,["A",("k",)," u",("k",)," = r",("k",)],x,48.3,w,5.5,size=10.6,color=col)
        math(s,["A",("k",)," W",("k",)," = B",("k",)],x,54.5,w,5.5,size=10.6,color=col)

    # Four actual cross-domain endpoints feed one shared retained-voltage
    # system. Dashed red lines are variable mappings, not electrical branches.
    txt(s,"两级接口电压保留",3,0.6,31.3,6,size=8.5,color="red",bold=True)
    line(s,(35.3,3.6),(144.6,3.6),"red",.65,dash=True)
    for x in [35.3,50.7,89.1,104.7]:
        line(s,(x,25.8),(x,3.6),"red",.65,dash=True)
        circ(s,x,3.6,1.1,"red","red",.4)
        circ(s,x,27.3,2.9,"white","red",1.1)
    route(s,[(144.6,3.6),(144.6,79.4),(143,79.4)],"red",.65,True,True)

    # Downward contributions and upward boundary corrections directly join
    # each local domain to the common Schur system; no independent lower panel.
    line(s,(19.9,61.4),(19.9,64.2),"blue",.95)
    txt(s,"主网方程",7.9,64.4,24,5.4,size=8.3,color="blue")
    line(s,(19.9,70.1),(19.9,74.4),"blue",.95,arrow=True)
    for xd,xu,xlabel in [(64.5,82.5,83.7),(117,134,135.0)]:
        col="green" if xd<100 else "orange"
        line(s,(xd,61.4),(xd,64.2),col,.95)
        math(s,["C",("k",)," W",("k",),",  C",("k",)," u",("k",)],xd-12,64.4,24,5.5,size=9.5,color=col)
        line(s,(xd,70.1),(xd,74.4),col,.95,arrow=True)
        line(s,(xu,74.4),(xu,61.4),"purple",.95,arrow=True)
        math(s,["Δx",("B",)],xlabel,65.0,9.5,5.8,size=10.5,color="purple")

    box(s,3,75,140,20,"blue_fill","blue",radius=.07,width=.85)
    txt(s,"公共 Schur 系统",6,76,134,5.5,size=9.7,color="blue",bold=True)
    math(s,["S = D − ∑",("k",)," C",("k",)," W",("k",)],5,82,50,6,size=10.6)
    math(s,["g = r",("B",)," − ∑",("k",)," C",("k",)," u",("k",)],55,82,50,6,size=10.6)
    math(s,["S Δx",("B",)," = g"],109,82,31,6,size=11.8,color="blue")
    txt(s,"统一求解主网未知量与两级接口端点电压",6,89.5,134,4.6,size=7.9,color="blue")
    txt(s,"配网与微网内部回代",3,97.1,51,5.8,size=8.4,color="purple",bold=True)
    math(s,["Δx",("k",)," = u",("k",)," − W",("k",)," Δx",("B",)],57,97.1,83,5.8,size=11.8,color="purple")
    notes(s,"图2-2 基于Schur补的主配微跨区边界协调。修订版将物理接线与代数角色放在同一计算域框内。"
          "红色空心圆为主配、配微跨域支路的两端节点，红色虚线表示端点电压未知量直接保留至公共系统，"
          "不是额外电气支路。全体主网未知量也直接保留。PV固定电压等已知控制量按节点类型处理。"
          "绿色、橙色向下箭头为配网、微网内部消元后的边界贡献CkWk、Ckuk。"
          "紫色向上箭头为统一边界修正量ΔxB回传；利用图底部的公式求内部变量修正量。"
          "Ak*dxk+Bk*dxB=rk；Ck*dxk+D*dxB=rB，r=-F。"
          "上下所有部分构成同一轮牛顿线性求解过程，两级接口同时进入同一Schur系统。"
          "P/Q由支路潮流方程计算。原PPT第14页提供接线风格，第11页提供光伏储能符号。")


def task(s,label,x,y,w,color,h=6):
    box(s,x,y,w,h,color+"_fill",color,radius=.13,width=.65)
    math(s,[label[0],(label[1:],)],x+.1,y,w-.2,h,size=8.5,color=color)


def figure_parallel(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    box(s,3,3,140,18,"blue_fill","blue",radius=.08,width=.75)
    txt(s,"局部任务集",5.5,4.5,28,6,size=9.6,color="blue",bold=True)
    txt(s,"估计各域计算量",5.5,11.3,28,5,size=7.6,color="muted")
    for lab,x in [("D1",38),("D2",48.5),("D3",59),("Dn",74)]:
        task(s,lab,x,8,9,"green",h=7)
    txt(s,"…",68.2,7.6,4.8,7.2,size=10,color="green")
    for lab,x in [("M1",93),("M2",103.5),("M3",114),("Mm",129)]:
        task(s,lab,x,8,9,"orange",h=7)
    txt(s,"…",123,7.6,5,7.2,size=10,color="orange")
    txt(s,"配网",47,15.7,24,4.3,size=7.1,color="green")
    txt(s,"微网",104,15.7,24,4.3,size=7.1,color="orange")

    line(s,(73,21.5),(73,24.7),"blue",1,arrow=True)
    txt(s,"负载均衡分配",5,24.2,33,6.3,size=9.3,color="teal",bold=True)
    txt(s,"大任务优先 → 分配至当前负载最小的线程",40,24.2,101,6.3,size=8.4,color="teal")
    line(s,(73,30.9),(73,34.3),"teal",1,arrow=True)

    box(s,3,35,96,34,"gray_fill","blue",radius=.08,width=.75)
    txt(s,"共享 CPU 线程",6,35.9,42,5.4,size=9.1,color="blue",bold=True,align="left")
    rows=[
        (43,[("D1",25,23,"green"),("M2",49.5,16,"orange"),("D6",67,23,"green")]),
        (51.3,[("M1",25,22,"orange"),("D3",48.5,20,"green"),("M5",70,20,"orange")]),
        (59.6,[("D2",25,17,"green"),("M3",43.5,14,"orange"),("D4",59,15,"green"),("M4",75.5,14.5,"orange")])]
    for i,(y,items) in enumerate(rows,1):
        math(s,["w",(str(i),)],6,y-.1,14,5.8,size=10,color="blue")
        line(s,(23,y+3),(94,y+3),"border",.45,dash=True)
        for label,x,w,col in items:
            task(s,label,x,y,w,col)
        line(s,(99.4,y+3),(106,y+3),"purple",.65,arrow=True)
    # A single barrier gathers every local contribution before the common solve.
    line(s,(107.4,43),(107.4,65.6),"purple",1.5)
    circ(s,107.4,43,1.8,"purple","purple",.5)
    circ(s,107.4,65.6,1.8,"purple","purple",.5)
    line(s,(108.3,54.3),(113.2,54.3),"purple",1,arrow=True)
    box(s,114,35,29,34,"purple_fill","purple",radius=.08,width=.75)
    txt(s,"贡献汇集",115,36.5,27,5.5,size=9.5,color="purple",bold=True)
    math(s,["C",("k",)," W",("k",)],116,45.3,25,6.5,size=12,color="purple")
    math(s,["C",("k",)," u",("k",)],116,53.1,25,6.5,size=12,color="purple")
    txt(s,"同步完成",115,62.1,27,4.8,size=7.8,color="purple")

    route(s,[(128.5,69.4),(128.5,74),(26.5,74),(26.5,78)],"purple",.85)
    box(s,58.6,71.5,41.6,4.6,"white","white",radius=0,width=.1)
    txt(s,"构建公共边界系统",59,71.1,41,5,size=8,color="purple")

    box(s,3,79,47,22,"blue_fill","blue",radius=.08,width=.75)
    box(s,58,79,40,22,"green_fill","green",radius=.08,width=.75)
    box(s,106,79,37,22,"gray_fill","teal",radius=.08,width=.75)
    txt(s,"Schur 边界求解",5,80.3,43,6,size=9.3,color="blue",bold=True)
    math(s,["S Δx",("B",)," = g"],5,88.5,43,8,size=12.5,color="blue")
    txt(s,"并行回代",60,80.3,36,6,size=9.3,color="green",bold=True)
    math(s,["Δx",("k",)," = u",("k",)," − W",("k",)," Δx",("B",)],59.5,88.5,37,8,size=10.7,color="green")
    txt(s,"状态更新与收敛判定",107,80.3,35,6,size=8.8,color="teal",bold=True)
    txt(s,"更新电压，检验功率残差",107,89.3,35,7,size=7.7,color="teal")
    line(s,(51,90),(57,90),"blue",1.1,arrow=True)
    line(s,(99,90),(105,90),"green",1.1,arrow=True)
    notes(s,"图2-3 分区并行计算与负载均衡调度。视觉依据为原PPT第16页。"
          "D为配网内部任务，M为微网内部任务，w为共享CPU工作线程；任务块宽度仅示意计算量，"
          "不代表测试计时或固定调度结果。示意三个线程不表示实际固定使用三个线程。"
          "当前程序以代价降序，将任务分配给容量允许且累计负载最小的线程。"
          "局部消元与回代使用Numba prange；全体主网未知量和跨域边界未知量在公共系统中协调。"
          "无主网、配网、微网三个顺序进程池。每轮牛顿更新后检查完整交流功率方程残差。")


def chart_font(font,size=9):
    font.name=FONT
    font.size=Pt(size)
    font.color.rgb=rgb("ink")
    font.bold=False


def figure_convergence(prs):
    s=prs.slides.add_slide(prs.slide_layouts[6])
    cases=json.loads((ROOT/"doc/reports/微网子系统验证.json").read_text())["cases"]
    data=XyChartData()
    vals=[]
    for i,case in enumerate(cases[:2]):
        series=data.add_series(["工况一","工况二"][i])
        row=case["iteration_microgrid_max_residual_mva"]
        assert len(row)==6 and all(v>0 for v in row)
        vals.append(row)
        for k,v in enumerate(row):
            series.add_data_point(k,v)
    with (HERE/"收敛曲线原始数据.csv").open("w",newline="",encoding="utf-8-sig") as f:
        wr=csv.writer(f);wr.writerow(["牛顿迭代次数","工况一_最大功率方程残差_MVA","工况二_最大功率方程残差_MVA"])
        wr.writerows((k,vals[0][k],vals[1][k]) for k in range(6))
    chart=s.shapes.add_chart(XL_CHART_TYPE.XY_SCATTER_LINES,Mm(1),Mm(1),Mm(144),Mm(102),data).chart
    chart.chart_style=10
    chart.has_title=False
    chart.has_legend=True
    chart.legend.position=XL_LEGEND_POSITION.TOP
    chart.legend.include_in_layout=True
    chart_font(chart.legend.font,9.5)
    for i,ser in enumerate(chart.series):
        col="blue" if i==0 else "orange"
        ser.format.line.color.rgb=rgb(col)
        ser.format.line.width=Pt(1.4)
        if i:
            ser.format.line.dash_style=MSO_LINE_DASH_STYLE.DASH
        ser.marker.style=XL_MARKER_STYLE.CIRCLE if i==0 else XL_MARKER_STYLE.SQUARE
        ser.marker.size=4 if i==0 else 5
        ser.marker.format.line.color.rgb=rgb(col)
        ser.marker.format.line.width=Pt(.9)
        ser.marker.format.fill.solid()
        ser.marker.format.fill.fore_color.rgb=rgb(col if i==0 else "white")
    xa,ya=chart.category_axis,chart.value_axis
    xa.minimum_scale=0;xa.maximum_scale=5;xa.major_unit=1
    xa.has_major_gridlines=False;xa.has_minor_gridlines=False
    xa.has_title=True;xa.axis_title.text_frame.text="牛顿迭代次数"
    ya.minimum_scale=1e-15;ya.maximum_scale=1;ya.major_unit=1000
    scale=ya._element.find("{http://schemas.openxmlformats.org/drawingml/2006/chart}scaling")
    lg=OxmlElement("c:logBase");lg.set("val","10");scale.insert(0,lg)
    ya.has_major_gridlines=True;ya.has_minor_gridlines=False
    ya.major_gridlines.format.line.color.rgb=rgb("grid")
    ya.major_gridlines.format.line.width=Pt(.5)
    ya.has_title=True;ya.axis_title.text_frame.text="微网内部最大功率方程残差 / MVA"
    ya.tick_labels.number_format="0E+0"
    ya.tick_labels.number_format_is_linked=False
    ns={"c":"http://schemas.openxmlformats.org/drawingml/2006/chart"}
    for ax,val in [(xa,"1e-15"),(ya,"0")]:
        chart_font(ax.tick_labels.font,8.5)
        ax.major_tick_mark=XL_TICK_MARK.OUTSIDE;ax.minor_tick_mark=XL_TICK_MARK.NONE
        ax.format.line.color.rgb=rgb("line");ax.format.line.width=Pt(.7)
        for p in ax.axis_title.text_frame.paragraphs:
            for r in p.runs:chart_font(r.font,9.5)
        for old in ax._element.findall("c:crosses",ns):ax._element.remove(old)
        e=OxmlElement("c:crossesAt");e.set("val",val)
        ca=ax._element.find("c:crossAx",ns)
        ax._element.insert(ax._element.index(ca)+1,e)
    for parent in [chart._chartSpace,chart.plots[0]._element.getparent()]:
        sppr=parent.find("{http://schemas.openxmlformats.org/drawingml/2006/chart}spPr")
        if sppr is None:
            sppr=OxmlElement("c:spPr")
            following={"txPr","externalData","printSettings","userShapes","extLst"}
            ind=next((i for i,child in enumerate(parent) if etree.QName(child).localname in following),len(parent))
            parent.insert(ind,sppr)
        for child in list(sppr):sppr.remove(child)
        sppr.append(OxmlElement("a:noFill"))
        ln=OxmlElement("a:ln");ln.append(OxmlElement("a:noFill"));sppr.append(ln)
        sppr.append(OxmlElement("a:effectLst"))
    notes(s,"图2-4 微网内部功率方程残差收敛曲线。视觉依据为原PPT第18页左图，"
          "但所有数据重新从doc/reports/微网子系统验证.json提取，未复用旧性能结论。"
          "纵轴为所有微网内部节点P/Q方程分量绝对值的最大值，单位MVA。"
          "横轴0表示初值，1至5分别表示牛顿更新后的状态。"
          "保留完整精度及末端浮点波动；不是全网最大残差。图表附原生可编辑数据。")


def main():
    HERE.mkdir(parents=True,exist_ok=True)
    prs=Presentation()
    prs.slide_width=Mm(W);prs.slide_height=Mm(H)
    prs.core_properties.title="主配微潮流计算技术报告最终四图"
    prs.core_properties.author="陈星延"
    prs.core_properties.subject="按原推进会PPT改绘的报告插图"
    icons=prepare_icons()
    figure_partition(prs)
    figure_schur(prs,icons)
    figure_parallel(prs)
    figure_convergence(prs)
    for i,s in enumerate(prs.slides,1):
        for p in s.shapes:
            if min(p.left,p.top)<-Mm(.1) or p.left+p.width>Mm(W+.1) or p.top+p.height>Mm(H+.1):
                raise ValueError((i,p.name,"outside slide"))
    dst=HERE/"主配微技术报告_最终四图_可编辑.pptx"
    prs.save(dst)
    print(dst)


if __name__=="__main__":
    main()
