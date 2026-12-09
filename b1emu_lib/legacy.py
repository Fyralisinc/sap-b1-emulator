"""OData v3 metadata and inline counts over the shared business query subset."""

from urllib.parse import quote, urlencode
from xml.etree import ElementTree as ET

from .query import QueryError, _parse_options, apply_query as apply_business_query


_V4_EDM = "{http://docs.oasis-open.org/odata/ns/edm}"
_V4_EDMX = "{http://docs.oasis-open.org/odata/ns/edmx}"
_COLLECTION_OPTIONS = {"$select", "$filter", "$orderby", "$skip", "$top", "$inlinecount"}
_LEGACY_TYPES = {"Edm.Date": "Edm.DateTime", "Edm.TimeOfDay": "Edm.Time"}


def metadata(v4_bytes):
    """Translate the shared model and its actions to OData v3 CSDL."""
    model = ET.fromstring(v4_bytes)
    schema = model.find(f"{_V4_EDMX}DataServices/{_V4_EDM}Schema")
    for element in schema.iter():
        element.tag = element.tag.removeprefix(_V4_EDM)
        declared_type = element.get("Type")
        if declared_type in _LEGACY_TYPES:
            element.set("Type", _LEGACY_TYPES[declared_type])
    schema.set("xmlns", "http://schemas.microsoft.com/ado/2009/11/edm")

    container = schema.find("EntityContainer")
    container.set("m:IsDefaultEntityContainer", "true")
    for old_import in container.findall("ActionImport"):
        container.remove(old_import)
    for action in schema.findall("Action"):
        attributes = {"Name": action.get("Name"), "m:HttpMethod": "POST"}
        if action.get("IsBound") == "true":
            attributes["IsBindable"] = "true"
        return_type = action.find("ReturnType")
        if return_type is not None:
            attributes["ReturnType"] = return_type.get("Type")
        function = ET.SubElement(container, "FunctionImport", attributes)
        function.extend(action.findall("Parameter"))
        schema.remove(action)

    root = ET.Element("edmx:Edmx", {
        "Version": "1.0",
        "xmlns:edmx": "http://schemas.microsoft.com/ado/2007/06/edmx",
        "xmlns:m": "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata",
    })
    services = ET.SubElement(root, "edmx:DataServices", {
        "m:DataServiceVersion": "3.0",
        "m:MaxDataServiceVersion": "3.0",
    })
    services.append(schema)
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def apply_query(entity, query, rows, *, page_size=20, keyed=False, fields=None):
    """Return results, a continuation query, and the requested inline count."""
    if keyed:
        result, next_query = apply_business_query(entity, query, rows, keyed=True, fields=fields)
        return result, next_query, None

    options = _parse_options(query, _COLLECTION_OPTIONS)
    inline_count = options.pop("$inlinecount", None)
    if inline_count not in (None, "allpages", "none"):
        raise QueryError("$inlinecount requires allpages or none.")

    result, next_query = apply_business_query(
        entity, urlencode(options, safe="$", quote_via=quote), rows,
        page_size=page_size, legacy_literals=True, fields=fields,
    )
    count = None
    if inline_count == "allpages":
        if "$filter" in options:
            unpaged, _ = apply_business_query(
                entity, urlencode({"$filter": options["$filter"]}, safe="$", quote_via=quote),
                rows, page_size=0, legacy_literals=True, fields=fields,
            )
            count = len(unpaged)
        else:
            count = len(rows)
    if inline_count is not None and next_query is not None:
        next_query += f"&$inlinecount={inline_count}"
    return result, next_query, count
