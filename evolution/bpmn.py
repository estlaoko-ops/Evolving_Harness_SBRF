"""Generate an acyclic process with BPMN DI and a local SVG preview."""
from collections import defaultdict
from pathlib import Path
from textwrap import wrap
from xml.etree import ElementTree as ET

NAMESPACES = {
    "bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL",
    "bpmndi": "http://www.omg.org/spec/BPMN/20100524/DI",
    "dc": "http://www.omg.org/spec/DD/20100524/DC",
    "di": "http://www.omg.org/spec/DD/20100524/DI",
}


def element(parent, tag, **attrs):
    return ET.SubElement(parent, tag, {key: str(value) for key, value in attrs.items()})


def validate(nodes, flows):
    incoming = defaultdict(list)
    outgoing = defaultdict(list)
    for i, edge in enumerate(flows):
        a, b = edge["source"], edge["target"]
        if not (0 <= a < b < len(nodes)):
            raise ValueError("Узлы должны идти в порядке выполнения, индексы с нуля")
        incoming[b].append(i)
        outgoing[a].append(i)
    for i, node in enumerate(nodes):
        kind = node["type"]
        if kind not in ("startEvent", "endEvent", "task", "exclusiveGateway", "parallelGateway"):
            raise ValueError("Недопустимый тип BPMN")
        if (kind == "startEvent") != (i == 0) or (i and not incoming[i]):
            raise ValueError("Нужен один старт и входящие связи для последующих узлов")
        if (kind == "endEvent") != (not outgoing[i]):
            raise ValueError("Все ветви должны завершаться конечным событием")
        if len(outgoing[i]) > 1:
            if not kind.endswith("Gateway"):
                raise ValueError("Используйте шлюз для ветвления")
            if kind == "exclusiveGateway" and any(not flows[f].get("label") for f in outgoing[i]):
                raise ValueError("Подпишите каждый исход исключающего шлюза")
    return incoming, outgoing


def generate(nodes, flows, title, folder: Path):
    incoming, outgoing = validate(nodes, flows)
    definitions = ET.Element("bpmn:definitions", {
        **{"xmlns:" + key: url for key, url in NAMESPACES.items()},
        "targetNamespace": "urn:evolving-harness:process",
    })
    process = element(definitions, "bpmn:process", id="Process", name=title, isExecutable="false")
    diagram = element(definitions, "bpmndi:BPMNDiagram", id="Diagram")
    plane = element(diagram, "bpmndi:BPMNPlane", id="Plane", bpmnElement="Process")
    svg = ET.Element("svg", xmlns="http://www.w3.org/2000/svg")
    marker = element(svg, "marker", id="arrow", refX=8, refY=4, markerWidth=8, markerHeight=8, orient="auto")
    element(marker, "path", d="M0,0 L8,4 L0,8 Z", fill="#245567")
    edge_layer = element(svg, "g", stroke="#245567", fill="none")
    art = element(svg, "g", stroke="#245567", fill="#edf8fd")
    labels = element(svg, "g", fill="#143444", **{"text-anchor": "middle", "font-family": "sans-serif", "font-size": "13"})

    cols = []
    rows = defaultdict(int)
    boxes = []
    for i, node in enumerate(nodes):
        kind, name = node["type"], node["name"]
        item = element(process, "bpmn:" + kind, id=f"N{i}", name=name)
        for flow in incoming[i]:
            element(item, "bpmn:incoming").text = f"F{flow}"
        for flow in outgoing[i]:
            element(item, "bpmn:outgoing").text = f"F{flow}"
        col = max((cols[flows[f]["source"]] + 1 for f in incoming[i]), default=0)
        cols.append(col)
        cx, cy = 120 + col * 310, 80 + rows[col] * 180
        rows[col] += 1
        if kind == "task":
            width, height = 180, 96
            element(art, "rect", x=cx-90, y=cy-48, width=width, height=height, rx=10)
        elif kind.endswith("Gateway"):
            width = height = 52
            element(art, "polygon", points=f"{cx-26},{cy} {cx},{cy-26} {cx+26},{cy} {cx},{cy+26}")
            element(labels, "text", x=cx, y=cy+4).text = "+" if kind == "parallelGateway" else "×"
        else:
            width = height = 36
            element(art, "circle", cx=cx, cy=cy, r=18, **{"stroke-width": 3 if kind == "endEvent" else 1})
        boxes.append((cx, cy, width))
        shape = element(plane, "bpmndi:BPMNShape", id=f"S{i}", bpmnElement=f"N{i}")
        element(shape, "dc:Bounds", x=cx-width//2, y=cy-height//2, width=width, height=height)
        lines = wrap(name, width=20)
        y = cy - 8 * len(lines) + 12 if kind == "task" else cy+44
        for line in lines:
            element(labels, "text", x=cx, y=y).text = line
            y += 16

    for i, flow in enumerate(flows):
        a, b, label = flow["source"], flow["target"], flow.get("label", "")
        element(process, "bpmn:sequenceFlow", id=f"F{i}", sourceRef=f"N{a}", targetRef=f"N{b}", name=label)
        edge = element(plane, "bpmndi:BPMNEdge", id=f"E{i}", bpmnElement=f"F{i}")
        x, y, w = boxes[a]
        u, v, t = boxes[b]
        x += w//2
        u -= t//2
        points = [(x, y)]
        if y != v:
            mid = (x + u)//2
            points.extend([(mid, y), (mid, v)])
        points.append((u, v))
        for px, py in points:
            element(edge, "di:waypoint", x=px, y=py)
        element(edge_layer, "polyline", points=" ".join(f"{px},{py}" for px, py in points),
                **{"marker-end": "url(#arrow)"})
        element(labels, "text", x=(points[-2][0]+u)//2, y=v-8).text = label
    svg.set("viewBox", f"0 0 {max(cols)*310+240} {max(rows.values())*180}")
    for root, filename in [(definitions, "process.bpmn"), (svg, "preview.svg")]:
        ET.indent(root)
        ET.ElementTree(root).write(folder / filename, encoding="utf-8", xml_declaration=True)
