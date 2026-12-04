"""Build four editable, report-sized PowerPoint illustrations.

All drawings and the convergence chart are native PowerPoint objects.
The source report is read only for its page width and is never rewritten.
"""

from __future__ import annotations

import json
from pathlib import Path

from lxml import etree
from pptx import Presentation
from pptx.chart.data import XyChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import (
    XL_CHART_TYPE,
    XL_LEGEND_POSITION,
    XL_MARKER_STYLE,
    XL_TICK_MARK,
)
from pptx.enum.dml import MSO_LINE_DASH_STYLE
from pptx.enum.shapes import MSO_AUTO_SHAPE_TYPE, MSO_CONNECTOR
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Mm, Pt


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FONT = "Noto Sans CJK SC"
MATH_FONT = "Times New Roman"
W, H = 146.0, 94.0
C = {
    "ink": "243246",
    "muted": "657184",
    "line": "778292",
    "light": "D9E0E8",
    "blue": "32659A",
    "blue_fill": "F2F6FB",
    "orange": "BB7B37",
    "orange_fill": "FCF7EF",
    "green": "43816D",
    "green_fill": "F0F7F3",
    "red": "B94548",
    "white": "FFFFFF",
    "gray_fill": "F7F8FA",
}


def rgb(v):
    return RGBColor.from_string(C.get(v, v))


def fill(shape, color):
    shape.fill.solid()
    shape.fill.fore_color.rgb = rgb(color)


def outline(shape, color="line", width=0.8, dashed=False):
    shape.line.color.rgb = rgb(color)
    shape.line.width = Pt(width)
    if dashed:
        shape.line.dash_style = MSO_LINE_DASH_STYLE.DASH
    # Native shape styles otherwise inherit the default PowerPoint shadow.
    sppr = shape._element.spPr
    for old in list(sppr):
        if etree.QName(old).localname in {"effectLst", "effectDag"}:
            sppr.remove(old)
    sppr.append(OxmlElement("a:effectLst"))
    style = shape._element.find("{http://schemas.openxmlformats.org/presentationml/2006/main}style")
    if style is not None:
        ref = style.find("{http://schemas.openxmlformats.org/drawingml/2006/main}effectRef")
        if ref is not None:
            ref.set("idx", "0")


def box(slide, x, y, w, h, color="white", edge="light", rounded=True,
        width=0.8, dashed=False, name=""):
    kind = MSO_AUTO_SHAPE_TYPE.ROUNDED_RECTANGLE if rounded else MSO_AUTO_SHAPE_TYPE.RECTANGLE
    s = slide.shapes.add_shape(kind, Mm(x), Mm(y), Mm(w), Mm(h))
    if rounded:
        s.adjustments[0] = 0.08
    fill(s, color)
    outline(s, edge, width, dashed)
    if name:
        s.name = name
    return s


def text(slide, content, x, y, w, h, size=9.5, color="ink", bold=False,
         align="center", valign=MSO_ANCHOR.MIDDLE, name=""):
    s = slide.shapes.add_textbox(Mm(x), Mm(y), Mm(w), Mm(h))
    if name:
        s.name = name
    tf = s.text_frame
    tf.clear()
    tf.margin_left = tf.margin_right = Mm(0.1)
    tf.margin_top = tf.margin_bottom = Mm(0.05)
    tf.word_wrap = False
    tf.vertical_anchor = valign
    for i, ln in enumerate(content.split("\n")):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = {"center": PP_ALIGN.CENTER, "left": PP_ALIGN.LEFT,
                       "right": PP_ALIGN.RIGHT}[align]
        p.space_before = p.space_after = Pt(0)
        p.line_spacing = 1.04
        r = p.add_run()
        r.text = ln
        r.font.name = FONT
        r.font.size = Pt(size)
        r.font.bold = bold
        r.font.color.rgb = rgb(color)
        ea = OxmlElement("a:ea")
        ea.set("typeface", FONT)
        r._r.get_or_add_rPr().append(ea)
    return s


def math(slide, parts, x, y, w, h, size=12.5, color="ink", name=""):
    """Editable mathematical text, with real baseline-shifted subscripts."""
    s = text(slide, "", x, y, w, h, size=size, name=name)
    p = s.text_frame.paragraphs[0]
    for part in parts:
        sub = isinstance(part, tuple)
        value = part[0] if sub else part
        r = p.add_run()
        r.text = value
        r.font.name = MATH_FONT
        r.font.size = Pt(size * 0.72 if sub else size)
        r.font.italic = True
        r.font.color.rgb = rgb(color)
        if sub:
            r._r.get_or_add_rPr().set("baseline", "-23000")
    return s


def line(slide, x1, y1, x2, y2, color="line", width=0.85,
         arrow=False, dashed=False, name=""):
    s = slide.shapes.add_connector(
        MSO_CONNECTOR.STRAIGHT, Mm(x1), Mm(y1), Mm(x2), Mm(y2)
    )
    outline(s, color, width, dashed)
    if arrow:
        end = OxmlElement("a:tailEnd")
        end.set("type", "triangle")
        end.set("w", "sm")
        end.set("len", "sm")
        s.line._get_or_add_ln().append(end)
    if name:
        s.name = name
    return s


def route(slide, points, color="line", width=0.85, arrow=True):
    for i, (a, b) in enumerate(zip(points, points[1:])):
        line(slide, *a, *b, color=color, width=width,
             arrow=arrow and i == len(points) - 2)


def node(slide, x, y, color="blue", boundary=False, diameter=2.5):
    d = 2.9 if boundary else diameter
    s = slide.shapes.add_shape(
        MSO_AUTO_SHAPE_TYPE.OVAL, Mm(x-d/2), Mm(y-d/2), Mm(d), Mm(d)
    )
    fill(s, "white" if boundary else color)
    outline(s, "red" if boundary else color, 1.1 if boundary else 0.65)
    s.name = "跨域支路端点" if boundary else "区域内部节点"
    return s


def transformer(slide, x, y1, y2):
    line(slide, x, y1, x, y2, color="ink", width=0.9)
    yc = (y1 + y2) / 2
    for yy in [yc - 0.7, yc + 0.7]:
        s = slide.shapes.add_shape(
            MSO_AUTO_SHAPE_TYPE.OVAL, Mm(x-1.15), Mm(yy-1.15), Mm(2.3), Mm(2.3)
        )
        s.fill.background()
        outline(s, "ink", 0.7)
        s.name = "接入变压器符号"


def notes(slide, title, content):
    slide.notes_slide.notes_text_frame.text = title + "\n\n" + content


def figure_network(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    box(s, 5, 4, 136, 23, "blue_fill", "blue", dashed=True, name="主网区域")
    for off, index in [(0, 1), (73, 2)]:
        box(s, 5+off, 34, 63, 24, "orange_fill", "orange", dashed=True,
            name=f"配网计算域{index}")
        box(s, 5+off, 65, 63, 22.5, "green_fill", "green", dashed=True,
            name=f"独立微网计算域{index}")

    main = [(32, 12), (53, 9), (76, 15), (99, 9), (119, 12), (38, 24), (111, 24)]
    edges = [(0,1),(1,2),(2,3),(3,4),(0,5),(1,5),(2,5),(2,6),(3,6),(4,6),(5,6)]
    for a, b in edges:
        line(s, *main[a], *main[b], color="blue", width=0.95)

    for off in [0, 73]:
        pts = [(38+off, 36), (24+off, 43), (15+off, 50), (31+off, 51),
               (49+off, 44), (58+off, 50), (49+off, 56)]
        for a,b in [(0,1),(1,2),(1,3),(0,4),(4,5),(4,6)]:
            line(s, *pts[a], *pts[b], color="orange", width=0.9)
        mg = [(49+off, 67), (36+off, 74), (23+off, 82), (53+off, 82)]
        for a,b in [(0,1),(1,2),(1,3)]:
            line(s, *mg[a], *mg[b], color="green", width=0.95)
        transformer(s, 38+off, 24, 36)
        transformer(s, 49+off, 56, 67)
        for j, (x,y) in enumerate(pts):
            node(s, x, y, "orange", boundary=j in [0,6])
        for j, (x,y) in enumerate(mg):
            node(s, x, y, "green", boundary=j==0)

    for i, (x,y) in enumerate(main):
        node(s, x, y, "blue", boundary=i in [5,6])
    text(s, "主网", 9, 6.8, 18, 5.5, size=10.5, color="blue", bold=True, align="left")
    for off, index in [(0,1), (73,2)]:
        text(s, f"配网计算域{index}", 9+off, 35.5, 27, 5,
             size=9.5, color="orange", bold=True, align="left")
        text(s, f"微网计算域{index}", 9+off, 66.3, 28, 5,
             size=9.5, color="green", bold=True, align="left")
        text(s, "负荷", 22+off, 72, 11, 4.5, size=8.5, color="green")
        text(s, "光伏", 15.5+off, 83, 15, 4, size=8.5, color="green")
        text(s, "储能", 46+off, 83, 15, 4, size=8.5, color="green")
        text(s, "PCC", 52+off, 53.4, 12, 4.3, size=8, color="muted")
    node(s, 14, 91, "line", diameter=2)
    text(s, "区域内节点", 17, 88.8, 27, 4.5, size=8.5, align="left", color="muted")
    node(s, 54, 91, boundary=True)
    text(s, "边界节点", 57, 88.8, 24, 4.5, size=8.5, align="left", color="muted")
    b = box(s, 96, 89.6, 7, 2.8, "white", "line", width=0.65, dashed=True)
    text(s, "计算域", 106, 88.8, 25, 4.5, size=8.5, align="left", color="muted")
    notes(s, "图2-1 主配微电网分区与边界节点示意图",
          "节点及连接为结构示意。图中保留主网、两个配网计算域和两个多节点微网。"
          "所有跨域支路两端的待求电压变量进入共同协调系统，主网待求变量也在全局保留部分。"
          "微网入口母线归属微网，其边界未知量进入协调系统，其余内部未知量参与局部消元。"
          "电气耦合加权规则在正文说明，不用重复的拓扑面板表达。")


def figure_schur(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    box(s, 8, 5, 130, 24, "blue_fill", "blue", width=0.9, name="全局边界协调器")
    text(s, "全局边界协调", 34, 6.5, 78, 6, size=11, bold=True, color="blue")
    math(s, ["S Δx", ("B", "sub"), " = g"], 38, 13, 70, 7, size=15)
    text(s, "Schur矩阵组装与求解", 35, 21, 76, 5, size=9, color="muted")

    domains = [(8, "配网计算域1", "orange"), (54, "配网计算域2", "orange"),
               (100, "微网计算域", "green")]
    for x, label, color in domains:
        # Independent vertical arrow pairs have no ambiguous bus crossings.
        line(s, x+8, 50, x+8, 29, arrow=True, width=0.85)
        line(s, x+30, 29, x+30, 50, arrow=True, width=0.85)
        text(s, "边界\n贡献", x-2, 34.5, 9, 10, size=8.5, color="muted")
        text(s, "电压\n修正", x+31, 34.5, 9, 10, size=8.5, color="muted")
        box(s, x, 50, 38, 21, color+"_fill", color, name=label)
        text(s, label, x+1, 51.7, 36, 5.3, size=10, color=color, bold=True)
        text(s, "局部消元", x+2, 58.2, 34, 4.7, size=9.2)
        text(s, "内部回代", x+2, 64, 34, 4.7, size=9.2)

    line(s, 7, 77, 139, 77, color="light", width=0.65)
    line(s, 81, 80, 81, 92, color="light", width=0.65)
    text(s, "局部消元", 7, 79.2, 71, 4.5, size=8.7, color="muted")
    math(s, ["A", ("k", "sub"), "u", ("k", "sub"), " = r", ("k", "sub"),
             "    A", ("k", "sub"), "W", ("k", "sub"), " = B", ("k", "sub")],
         5, 84.5, 75, 6.5, size=11.8)
    text(s, "内部回代", 84, 79.2, 57, 4.5, size=8.7, color="muted")
    math(s, ["Δx", ("k", "sub"), " = u", ("k", "sub"), " − W", ("k", "sub"),
             "Δx", ("B", "sub")], 84, 84.5, 57, 6.5, size=11.8)
    notes(s, "图2-2 基于Schur补的跨区边界协调原理图",
          "A_k为内部雅可比块，B_k和C_k为内外耦合块，D为全局保留块，r为负功率不平衡向量。"
          "局部求解A_k u_k=r_k和A_k W_k=B_k；向协调器提交C_k W_k与C_k u_k。"
          "S=D−ΣC_kW_k，g=r_B−ΣC_ku_k，协调器求解SΔx_B=g。"
          "分发时仅传送各域所需的边界电压修正量。"
          "边界向量只包含实际待求的相角和幅值。P/Q由电压和支路模型计算，用于功率校核。")


def figure_flow(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    box(s, 28, 3, 90, 12, "gray_fill", "line", name="迭代前任务准备")
    text(s, "计算工作量估计与均衡任务分配", 30, 4.2, 86, 5.4, size=10, bold=True)
    text(s, "结构分析与任务分配在迭代前完成", 30, 10, 86, 3.9,
         size=8, color="muted")
    route(s, [(73,15),(73,22),(26.5,22),(26.5,30)])

    items = [
        (7,30,"方程与雅可比更新","white","line"),
        (54,30,"局部并行消元","green_fill","green"),
        (101,30,"Schur边界协调","blue_fill","blue"),
        (101,55,"内部并行回代","green_fill","green"),
        (54,55,"完整线性残差校核","white","line"),
        (7,55,"全网电压更新","white","line"),
    ]
    for x,y,label,bg,edge in items:
        box(s, x, y, 39, 13, bg, edge, name=label)
        if label=="Schur边界协调":
            text(s, label, x+1, y+1.2, 37, 5.5, size=9.5, color="blue", bold=True)
            math(s, ["S Δx", ("B", "sub"), " = g"], x+2, y+7, 35, 4.8, size=11.8)
        else:
            text(s, label, x+1, y+1, 37, 11, size=9.5,
                 color="green" if edge=="green" else "ink", bold=edge=="green")
    line(s,46,36.5,54,36.5,arrow=True)
    line(s,93,36.5,101,36.5,arrow=True)
    line(s,120.5,43,120.5,55,arrow=True)
    line(s,101,61.5,93,61.5,arrow=True)
    line(s,54,61.5,46,61.5,arrow=True)
    line(s,26.5,68,26.5,78.5,arrow=True)

    d = s.shapes.add_shape(MSO_AUTO_SHAPE_TYPE.DIAMOND, Mm(12.5), Mm(78.5), Mm(28), Mm(11.5))
    fill(d,"white")
    outline(d,"line",0.85)
    d.name="全网非线性功率不平衡收敛判断"
    text(s,"全网收敛",15,81.2,23,5.5,size=9)
    line(s,40.5,84.25,66,84.25,arrow=True)
    text(s,"是",48,78.4,10,5,size=9,color="muted")
    box(s,66,79,51,10.5,"gray_fill","line",name="输出潮流结果")
    text(s,"输出潮流结果",68,80,47,8.5,size=10)
    route(s,[(12.5,84.25),(2.5,84.25),(2.5,25),(26.5,25),(26.5,30)])
    text(s,"否",3.2,77.8,8,5,size=9,color="muted")
    notes(s,"图2-3 分区并行潮流求解流程图",
          "绿色框为局部并行计算阶段，蓝色框为全局边界协调阶段。"
          "局部消元完成后才能组装并求解Schur系统，内部回代完成后检查完整线性方程残差。"
          "更新电压后重新计算完整交流功率不平衡，决定继续迭代或输出结果。"
          "结构分析、符号准备和任务分配可以在符合结构一致性条件时复用，矩阵数值每轮更新。"
          "图中不展示异常退出分支，异常数值和未达线性精度要求时应报告求解失败。")


def apply_chart_font(font, size=9):
    font.name=FONT
    font.size=Pt(size)
    font.color.rgb=rgb("ink")
    font.bold=False


def set_log_axis(axis, base="10"):
    scaling=axis._element.find("{http://schemas.openxmlformats.org/drawingml/2006/chart}scaling")
    e=OxmlElement("c:logBase")
    e.set("val",base)
    scaling.insert(0,e)


def figure_convergence(prs):
    s=prs.slides.add_slide(prs.slide_layouts[6])
    records=json.loads((ROOT/"doc/reports/微网子系统验证.json").read_text())["cases"]
    data=XyChartData()
    for i,case in enumerate(records,1):
        series=data.add_series(f"工况{i}")
        for k,v in enumerate(case["iteration_microgrid_max_residual_mva"]):
            series.add_data_point(k,v)
    chart=s.shapes.add_chart(XL_CHART_TYPE.XY_SCATTER_LINES,Mm(0.5),Mm(0.8),Mm(145),Mm(92),data).chart
    chart.chart_style=10
    chart.has_title=False
    chart.has_legend=True
    chart.legend.position=XL_LEGEND_POSITION.TOP
    chart.legend.include_in_layout=True
    apply_chart_font(chart.legend.font,9)
    for i,series in enumerate(chart.series):
        series.format.line.color.rgb=rgb("blue" if i==0 else "orange")
        series.format.line.width=Pt(1.25)
        if i:
            series.format.line.dash_style=MSO_LINE_DASH_STYLE.DASH
        series.marker.style=XL_MARKER_STYLE.CIRCLE if i==0 else XL_MARKER_STYLE.SQUARE
        series.marker.size=4 if i==0 else 5
        series.marker.format.line.color.rgb=rgb("blue" if i==0 else "orange")
        series.marker.format.line.width=Pt(0.9)
        if i==0:
            series.marker.format.fill.solid()
            series.marker.format.fill.fore_color.rgb=rgb("blue")
        else:
            series.marker.format.fill.background()
    xaxis,yaxis=chart.category_axis,chart.value_axis
    xaxis.minimum_scale=0
    xaxis.maximum_scale=5
    xaxis.major_unit=1
    xaxis.has_major_gridlines=False
    xaxis.has_minor_gridlines=False
    xaxis.has_title=True
    xaxis.axis_title.text_frame.text="牛顿迭代次数"
    yaxis.minimum_scale=1e-15
    yaxis.maximum_scale=1
    set_log_axis(yaxis, "10")
    # A factor of 1000 gives one labelled tick every three decades.
    yaxis.major_unit=1000
    yaxis.has_major_gridlines=True
    yaxis.has_minor_gridlines=False
    yaxis.major_gridlines.format.line.color.rgb=rgb("light")
    yaxis.major_gridlines.format.line.width=Pt(0.45)
    yaxis.has_title=True
    yaxis.axis_title.text_frame.text="微网内部最大功率方程残差 / MVA"
    yaxis.tick_labels.number_format="0E+0"
    yaxis.tick_labels.number_format_is_linked=False
    for axis in [xaxis,yaxis]:
        apply_chart_font(axis.tick_labels.font,8.5)
        axis.major_tick_mark=XL_TICK_MARK.OUTSIDE
        axis.minor_tick_mark=XL_TICK_MARK.NONE
        axis.format.line.color.rgb=rgb("line")
        axis.format.line.width=Pt(0.7)
        for p in axis.axis_title.text_frame.paragraphs:
            for r in p.runs:
                apply_chart_font(r.font,9.5)
    # Put the x axis at the bottom rather than at the logarithmic upper limit.
    ns={"c":"http://schemas.openxmlformats.org/drawingml/2006/chart"}
    for axis,val in [(xaxis,"1e-15"),(yaxis,"0")]:
        for old in axis._element.findall("c:crosses",ns):
            axis._element.remove(old)
        e=OxmlElement("c:crossesAt")
        e.set("val",val)
        cross_ax=axis._element.find("c:crossAx",ns)
        axis._element.insert(axis._element.index(cross_ax)+1,e)
    # Explicitly remove chart and plot frames inherited from the chart style.
    for parent in [chart._chartSpace, chart.plots[0]._element.getparent()]:
        sppr=parent.find("{http://schemas.openxmlformats.org/drawingml/2006/chart}spPr")
        if sppr is None:
            sppr=OxmlElement("c:spPr")
            # Preserve the OOXML element order for desktop PowerPoint.
            following={"txPr","externalData","printSettings","userShapes","extLst"}
            insertion=next((i for i,child in enumerate(parent)
                            if etree.QName(child).localname in following),len(parent))
            parent.insert(insertion,sppr)
        for child in list(sppr):
            sppr.remove(child)
        sppr.append(OxmlElement("a:noFill"))
        ln=OxmlElement("a:ln")
        ln.append(OxmlElement("a:noFill"))
        sppr.append(ln)
        sppr.append(OxmlElement("a:effectLst"))
    notes(s,"图2-4 微网内部功率方程残差收敛曲线",
          "图中数据直接取自当前微网验证记录，未平滑、未删减末端波动。"
          "每个点为所有微网内部节点有功、无功功率方程残差绝对值的最大值，单位MVA。"
          "横轴0表示初始状态，1至5表示五次牛顿更新后的状态。"
          "曲线只反映微网内部方程残差，全网收敛仍由完整交流潮流方程判断。"
          "本页为原生可编辑散点连线图，嵌入工作簿包含完整精度数据。")


def check_bounds(prs):
    errors=[]
    for i,s in enumerate(prs.slides,1):
        for shape in s.shapes:
            if min(shape.left,shape.top)<-Mm(0.1) or shape.left+shape.width>Mm(W+0.1) or shape.top+shape.height>Mm(H+0.1):
                errors.append((i,shape.name,shape.left,shape.top,shape.width,shape.height))
    if errors:
        raise RuntimeError(f"Objects outside slide: {errors}")


def main():
    HERE.mkdir(parents=True,exist_ok=True)
    prs=Presentation()
    prs.slide_width=Mm(W)
    prs.slide_height=Mm(H)
    props=prs.core_properties
    props.title="主配微潮流计算技术报告配图"
    props.author="陈星延"
    props.subject="主配微分区、Schur边界协调、并行求解与残差收敛"
    props.keywords="技术报告,主配微,潮流计算,Schur,可编辑配图"
    for fn in [figure_network,figure_schur,figure_flow,figure_convergence]:
        fn(prs)
    check_bounds(prs)
    out=HERE/"主配微潮流计算_报告配图_可编辑.pptx"
    prs.save(out)
    print(out)


if __name__=="__main__":
    main()
