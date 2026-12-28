"""Small Exchange Web Services client for the authenticated user's mailbox."""
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

from .transport import request


NS = {
    "s": "http://schemas.xmlsoap.org/soap/envelope/",
    "m": "http://schemas.microsoft.com/exchange/services/2006/messages",
    "t": "http://schemas.microsoft.com/exchange/services/2006/types",
}
for prefix, uri in NS.items():
    ET.register_namespace(prefix, uri)


def child(parent, name, text=None, **attrs):
    prefix, tag = name.split(":")
    node = ET.SubElement(parent, f"{{{NS[prefix]}}}{tag}", attrs)
    node.text = text
    return node


def exchange(action, operation):
    envelope = ET.Element(f"{{{NS['s']}}}Envelope")
    header = child(envelope, "s:Header")
    child(header, "t:RequestServerVersion", Version="Exchange2013")
    child(envelope, "s:Body").append(operation)
    raw = request("EWS", method="POST", action=action, body=ET.tostring(envelope, encoding="utf-8"))
    doc = ET.fromstring(raw)
    codes = doc.findall(".//m:ResponseCode", NS)
    if not codes or any(code.text != "NoError" for code in codes):
        code = next((node.text for node in codes if node.text != "NoError"), "SOAP fault")
        raise RuntimeError(f"EWS {action}: {code}")
    return doc


def operation(action):
    return ET.Element(f"{{{NS['m']}}}{action}")


def folder_ref(parent, folder):
    if folder in ("inbox", "calendar", "sentitems", "drafts", "deleteditems", "junkemail"):
        child(parent, "t:DistinguishedFolderId", Id=folder)
    else:
        child(parent, "t:FolderId", Id=folder)


def iso_utc(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Для календаря укажите часовой пояс")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def items(doc):
    output = []
    for item in doc.findall(".//{*}Items/*"):
        ref = item.find("t:ItemId", NS)
        if ref is None:
            continue
        fields = {"id": ref.get("Id"), "change_key": ref.get("ChangeKey")}
        for key in ("Subject", "DateTimeReceived", "IsRead", "Start", "End", "Location", "Body"):
            value = item.findtext("t:" + key, namespaces=NS)
            if value is not None:
                fields[key] = value
        fields["from"] = item.findtext("t:From/t:Mailbox/t:EmailAddress", namespaces=NS)
        fields["categories"] = [node.text for node in item.findall("t:Categories/t:String", NS)]
        output.append(fields)
    return output


def find(query="", folder="inbox", limit=20, window=None):
    op = operation("FindItem")
    op.set("Traversal", "Shallow")
    shape = child(op, "m:ItemShape")
    child(shape, "t:BaseShape", "IdOnly")
    props = child(shape, "t:AdditionalProperties")
    extra = (["calendar:Start", "calendar:End", "calendar:Location"] if window
             else ["message:From", "message:IsRead", "item:DateTimeReceived", "item:Categories"])
    for field in ["item:Subject"] + extra:
        child(props, "t:FieldURI", FieldURI=field)
    if window:
        start, end = window
        child(op, "m:CalendarView", StartDate=iso_utc(start), EndDate=iso_utc(end),
              MaxEntriesReturned="100")
    else:
        child(op, "m:IndexedPageItemView", MaxEntriesReturned=str(limit), Offset="0",
              BasePoint="Beginning")
        if query:
            restriction = child(op, "m:Restriction")
            contains = child(restriction, "t:Contains", ContainmentMode="Substring",
                             ContainmentComparison="IgnoreCase")
            child(contains, "t:FieldURI", FieldURI="item:Subject")
            child(contains, "t:Constant", Value=query)
        order = child(child(op, "m:SortOrder"), "t:FieldOrder", Order="Descending")
        child(order, "t:FieldURI", FieldURI="item:DateTimeReceived")
    folder_ref(child(op, "m:ParentFolderIds"), folder)
    return items(exchange("FindItem", op))


def read(id):
    op = operation("GetItem")
    shape = child(op, "m:ItemShape")
    child(shape, "t:BaseShape", "AllProperties")
    child(shape, "t:BodyType", "Text")
    child(child(op, "m:ItemIds"), "t:ItemId", Id=id)
    return items(exchange("GetItem", op))[0]


def compose(to, subject, body, send=False):
    if "@" not in to or any(c in to for c in ",;\r\n"):
        raise ValueError("Укажите один почтовый адрес")
    op = operation("CreateItem")
    op.set("MessageDisposition", "SendAndSaveCopy" if send else "SaveOnly")
    folder_ref(child(op, "m:SavedItemFolderId"), "sentitems" if send else "drafts")
    message = child(child(op, "m:Items"), "t:Message")
    child(message, "t:Subject", subject)
    child(message, "t:Body", body, BodyType="Text")
    mailbox = child(child(message, "t:ToRecipients"), "t:Mailbox")
    child(mailbox, "t:EmailAddress", to)
    response = exchange("CreateItem", op)
    return {"sent": send, "items": items(response)}


def move(id, folder):
    op = operation("MoveItem")
    folder_ref(child(op, "m:ToFolderId"), folder)
    child(child(op, "m:ItemIds"), "t:ItemId", Id=id)
    return {"ok": True, "items": items(exchange("MoveItem", op))}


def categorize(id, categories):
    op = operation("UpdateItem")
    op.set("ConflictResolution", "NeverOverwrite")
    op.set("MessageDisposition", "SaveOnly")
    change = child(child(op, "m:ItemChanges"), "t:ItemChange")
    child(change, "t:ItemId", Id=id, ChangeKey=read(id)["change_key"])
    updates = child(change, "t:Updates")
    update = child(updates, "t:SetItemField" if categories else "t:DeleteItemField")
    child(update, "t:FieldURI", FieldURI="item:Categories")
    if categories:
        target = child(child(update, "t:Message"), "t:Categories")
        for value in categories:
            child(target, "t:String", value)
    exchange("UpdateItem", op)
    return {"ok": True}
