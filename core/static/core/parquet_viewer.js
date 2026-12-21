(function () {
  "use strict";

  var PAGE_SIZE = 100;
  // Confirmed browser safety bound: a single row group exceeding 256 MiB of
  // uncompressed column bytes without a Parquet v2 page offset index requires
  // decompressing hundreds of megabytes in JS memory for 100 rows. Above this
  // threshold we still show footer, schema, Python code and stored statistics,
  // and degrade row preview plainly instead of stalling or crashing the tab.
  var MAX_UNINDEXED_ROW_GROUP_BYTES = 256 * 1024 * 1024;
  var MAX_FOOTER_BYTES = 64 * 1024 * 1024;

  var utf8Decoder = new TextDecoder("utf-8", { fatal: false, ignoreBOM: true });

  function formatInt(value) {
    if (typeof value === "bigint") {
      return value.toLocaleString("en-US");
    }
    if (typeof value === "number" && Number.isFinite(value)) {
      return Math.trunc(value).toLocaleString("en-US");
    }
    return String(value);
  }

  function formatByteSize(bytes) {
    var exact = formatInt(bytes) + (bytes === 1 ? " byte" : " bytes");
    if (bytes < 1024) {
      return exact;
    }
    var kib = bytes / 1024;
    if (kib < 1024) {
      return exact + " (" + kib.toFixed(1) + " KiB)";
    }
    var mib = kib / 1024;
    if (mib < 1024) {
      return exact + " (" + mib.toFixed(1) + " MiB)";
    }
    var gib = mib / 1024;
    return exact + " (" + gib.toFixed(2) + " GiB)";
  }

  function formatHumanMiB(bytes) {
    return (bytes / (1024 * 1024)).toFixed(1) + " MiB";
  }

  function escapePythonDoubleQuoted(text) {
    return String(text || "data.parquet")
      .replace(/\\/g, "\\\\")
      .replace(/"/g, '\\"')
      .replace(/[\r\n]+/g, " ");
  }

  function isStringAnnotated(element) {
    if (!element) return false;
    var ct = element.converted_type;
    var lt = element.logical_type && element.logical_type.type;
    return (
      ct === "UTF8" ||
      ct === "ENUM" ||
      ct === "JSON" ||
      lt === "STRING" ||
      lt === "ENUM" ||
      lt === "JSON"
    );
  }

  function isDateOnly(element) {
    if (!element) return false;
    return (
      element.converted_type === "DATE" ||
      Boolean(element.logical_type && element.logical_type.type === "DATE")
    );
  }

  function isTimestamp(element) {
    if (!element) return false;
    var ct = element.converted_type;
    var lt = element.logical_type && element.logical_type.type;
    return (
      element.type === "INT96" ||
      ct === "TIMESTAMP_MILLIS" ||
      ct === "TIMESTAMP_MICROS" ||
      lt === "TIMESTAMP"
    );
  }

  function isDecimal(element) {
    if (!element) return false;
    return (
      element.converted_type === "DECIMAL" ||
      Boolean(element.logical_type && element.logical_type.type === "DECIMAL")
    );
  }

  function isBinaryColumn(element) {
    if (!element) return false;
    if (element.type === "BYTE_ARRAY") {
      return !isStringAnnotated(element) && !isDecimal(element);
    }
    if (element.type === "FIXED_LEN_BYTE_ARRAY") {
      var lt = element.logical_type && element.logical_type.type;
      return !isDecimal(element) && lt !== "UUID" && lt !== "FLOAT16";
    }
    return false;
  }

  function formatPhysicalType(element, hasChildren) {
    if (!element || (!element.type && hasChildren)) {
      return "GROUP";
    }
    if (element.type === "FIXED_LEN_BYTE_ARRAY" && element.type_length) {
      return "FIXED_LEN_BYTE_ARRAY(" + element.type_length + ")";
    }
    return element.type || "GROUP";
  }

  function formatLogicalType(element) {
    if (!element) return "—";
    var lt = element.logical_type;
    if (lt && lt.type) {
      if (lt.type === "DECIMAL") {
        return "DECIMAL(" + lt.precision + ", " + lt.scale + ")";
      }
      if (lt.type === "TIMESTAMP" || lt.type === "TIME") {
        var zone = lt.isAdjustedToUTC ? "UTC" : "local";
        return lt.type + "(" + lt.unit + ", " + zone + ")";
      }
      if (lt.type === "INTEGER") {
        return (lt.isSigned ? "INT" : "UINT") + "_" + lt.bitWidth;
      }
      return lt.type;
    }
    if (element.converted_type) {
      if (element.converted_type === "DECIMAL") {
        var p = element.precision != null ? element.precision : "?";
        var s = element.scale != null ? element.scale : 0;
        return "DECIMAL(" + p + ", " + s + ")";
      }
      return element.converted_type;
    }
    return "—";
  }

  function formatHeaderType(element, hasChildren) {
    var logical = formatLogicalType(element);
    var physical = formatPhysicalType(element, hasChildren);
    if (logical !== "—") {
      return logical + " · " + physical;
    }
    return physical;
  }

  function explainSchemaElement(element, hasChildren) {
    if (!element) return "Schema group";
    var lt = element.logical_type && element.logical_type.type;
    var ct = element.converted_type;
    if (!element.type && hasChildren) {
      if (lt === "LIST" || ct === "LIST") return "Nested list container";
      if (lt === "MAP" || ct === "MAP" || ct === "MAP_KEY_VALUE") {
        return "Nested key-value map container";
      }
      return "Nested struct group";
    }
    if (lt === "STRING" || ct === "UTF8") return "UTF-8 text string";
    if (lt === "JSON" || ct === "JSON") return "JSON text encoded in UTF-8";
    if (lt === "ENUM" || ct === "ENUM") return "Enumerated UTF-8 string";
    if (lt === "UUID") return "128-bit UUID";
    if (lt === "DATE" || ct === "DATE") return "Calendar date (UTC)";
    if (lt === "TIMESTAMP" || ct === "TIMESTAMP_MILLIS" || ct === "TIMESTAMP_MICROS") {
      var unit =
        (element.logical_type && element.logical_type.unit) ||
        (ct === "TIMESTAMP_MILLIS" ? "MILLIS" : "MICROS");
      var utc =
        element.logical_type != null ? element.logical_type.isAdjustedToUTC : true;
      return (utc ? "UTC timestamp" : "Local timestamp") + " (" + unit.toLowerCase() + ")";
    }
    if (element.type === "INT96") return "Legacy 96-bit nanosecond timestamp";
    if (lt === "TIME" || ct === "TIME_MILLIS" || ct === "TIME_MICROS") {
      return "Time of day";
    }
    if (isDecimal(element)) {
      var prec =
        (element.logical_type && element.logical_type.precision) ||
        element.precision ||
        "?";
      var scale =
        (element.logical_type && element.logical_type.scale != null
          ? element.logical_type.scale
          : element.scale) || 0;
      return "Exact decimal (precision " + prec + ", scale " + scale + ")";
    }
    if (lt === "INTEGER") {
      return (
        element.logical_type.bitWidth +
        "-bit " +
        (element.logical_type.isSigned ? "signed" : "unsigned") +
        " integer"
      );
    }
    if (ct && /^(U?INT)_(8|16|32|64)$/.test(ct)) {
      var unsigned = ct.indexOf("UINT_") === 0;
      var bits = ct.split("_")[1];
      return bits + "-bit " + (unsigned ? "unsigned" : "signed") + " integer";
    }
    if (lt === "FLOAT16") return "16-bit half-precision float";
    switch (element.type) {
      case "BOOLEAN":
        return "Boolean (true or false)";
      case "INT32":
        return "32-bit signed integer";
      case "INT64":
        return "64-bit signed integer";
      case "FLOAT":
        return "32-bit single-precision float";
      case "DOUBLE":
        return "64-bit double-precision float";
      case "BYTE_ARRAY":
        return "Raw binary byte array";
      case "FIXED_LEN_BYTE_ARRAY":
        return "Fixed-length binary (" + (element.type_length || 0) + " bytes)";
      default:
        return "Parquet field";
    }
  }

  function flattenSchemaTree(rootTree) {
    var rows = [];
    var leaves = [];
    function walk(node, depth, prefixPath) {
      if (!node || !node.element) return;
      var el = node.element;
      var children = Array.isArray(node.children) ? node.children : [];
      var hasChildren = children.length > 0;
      var fullPath = prefixPath.concat([el.name]);
      var row = {
        name: el.name,
        path: fullPath,
        pathKey: fullPath.join("."),
        depth: depth,
        element: el,
        hasChildren: hasChildren,
        physical: formatPhysicalType(el, hasChildren),
        logical: formatLogicalType(el),
        repetition: String(el.repetition_type || "OPTIONAL").toLowerCase(),
        meaning: explainSchemaElement(el, hasChildren),
      };
      rows.push(row);
      if (!hasChildren && el.type) {
        leaves.push(row);
      }
      for (var i = 0; i < children.length; i += 1) {
        walk(children[i], depth + 1, fullPath);
      }
    }
    var topChildren = (rootTree && rootTree.children) || [];
    for (var i = 0; i < topChildren.length; i += 1) {
      walk(topChildren[i], 0, []);
    }
    return { rows: rows, leaves: leaves };
  }

  function buildPlainTextSchema(fileName, schemaRows) {
    var lines = ["# Schema for " + fileName];
    for (var i = 0; i < schemaRows.length; i += 1) {
      var r = schemaRows[i];
      var indent = "";
      for (var d = 0; d < r.depth; d += 1) {
        indent += "  ";
      }
      var typeDesc =
        r.logical !== "—" ? r.physical + " (" + r.logical + ")" : r.physical;
      lines.push(indent + r.name + ": " + typeDesc + " [" + r.repetition + "]");
    }
    return lines.join("\n");
  }

  function buildPythonSnippet(fileName) {
    var safeName = escapePythonDoubleQuoted(fileName);
    return (
      'import pandas as pd\n\n' +
      'df = pd.read_parquet("' +
      safeName +
      '")\n' +
      "print(df.info())\n" +
      "print(df.head())"
    );
  }

  function formatDateValue(date, dateOnly) {
    if (!(date instanceof Date) || Number.isNaN(date.getTime())) {
      return String(date);
    }
    var iso = date.toISOString();
    if (dateOnly) {
      return iso.slice(0, 10);
    }
    return iso.replace("T", " ").replace(/\.000Z$/, " UTC").replace(/Z$/, " UTC");
  }

  function jsonReplacer(_key, val) {
    if (typeof val === "bigint") {
      var asNum = Number(val);
      return Number.isSafeInteger(asNum) ? asNum : val.toString();
    }
    if (val instanceof Uint8Array) {
      return "<" + val.byteLength + (val.byteLength === 1 ? " byte>" : " bytes>");
    }
    if (val instanceof ArrayBuffer) {
      return "<" + val.byteLength + (val.byteLength === 1 ? " byte>" : " bytes>");
    }
    if (ArrayBuffer.isView(val) && !(val instanceof DataView)) {
      return Array.from(val);
    }
    return val;
  }

  function formatCellForDisplay(value, element) {
    if (value === null || value === undefined) {
      return { text: "null", kind: "null" };
    }
    if (value instanceof Date) {
      return { text: formatDateValue(value, isDateOnly(element)), kind: "scalar" };
    }
    if (value instanceof Uint8Array || value instanceof ArrayBuffer) {
      var len = value.byteLength;
      if (element && isStringAnnotated(element) && value instanceof Uint8Array) {
        return { text: utf8Decoder.decode(value), kind: "scalar" };
      }
      return {
        text: len + (len === 1 ? " byte" : " bytes"),
        kind: "binary",
      };
    }
    if (typeof value === "bigint") {
      return { text: value.toString(), kind: "scalar" };
    }
    if (typeof value === "number") {
      if (Number.isFinite(value) && isDecimal(element)) {
        var scale =
          (element.logical_type && element.logical_type.scale != null
            ? element.logical_type.scale
            : element.scale) || 0;
        if (scale > 0 && scale <= 20) {
          return { text: value.toFixed(scale), kind: "scalar" };
        }
      }
      return { text: String(value), kind: "scalar" };
    }
    if (typeof value === "boolean") {
      return { text: value ? "true" : "false", kind: "scalar" };
    }
    if (typeof value === "string") {
      return { text: value, kind: "scalar" };
    }
    if (Array.isArray(value) || typeof value === "object") {
      try {
        return { text: JSON.stringify(value, jsonReplacer), kind: "json" };
      } catch (_err) {
        return { text: String(value), kind: "scalar" };
      }
    }
    return { text: String(value), kind: "scalar" };
  }

  function formatCellForExport(value, element) {
    if (value === null || value === undefined) {
      return null;
    }
    if (value instanceof Date) {
      return isDateOnly(element) ? value.toISOString().slice(0, 10) : value.toISOString();
    }
    if (value instanceof Uint8Array || value instanceof ArrayBuffer) {
      if (element && isStringAnnotated(element) && value instanceof Uint8Array) {
        return utf8Decoder.decode(value);
      }
      return "<" + value.byteLength + (value.byteLength === 1 ? " byte>" : " bytes>");
    }
    if (typeof value === "bigint") {
      var n = Number(value);
      return Number.isSafeInteger(n) ? n : value.toString();
    }
    if (typeof value === "number" && Number.isFinite(value) && isDecimal(element)) {
      var scale =
        (element.logical_type && element.logical_type.scale != null
          ? element.logical_type.scale
          : element.scale) || 0;
      if (scale > 0 && scale <= 20) {
        return Number(value.toFixed(scale));
      }
    }
    if (Array.isArray(value) || typeof value === "object") {
      try {
        return JSON.parse(JSON.stringify(value, jsonReplacer));
      } catch (_err) {
        return String(value);
      }
    }
    return value;
  }

  function compareStatValues(a, b) {
    if (a instanceof Date && b instanceof Date) {
      return a.getTime() - b.getTime();
    }
    if (a instanceof Uint8Array && b instanceof Uint8Array) {
      var minLen = Math.min(a.length, b.length);
      for (var i = 0; i < minLen; i += 1) {
        if (a[i] !== b[i]) return a[i] - b[i];
      }
      return a.length - b.length;
    }
    if (typeof a === "number" && typeof b === "number") {
      if (Number.isNaN(a)) return 1;
      if (Number.isNaN(b)) return -1;
      return a < b ? -1 : a > b ? 1 : 0;
    }
    if (a < b) return -1;
    if (a > b) return 1;
    return 0;
  }

  function extractFooterColumnStatistics(metadata, leaves) {
    var rowGroups = metadata.row_groups || [];
    var totalRows = Number(metadata.num_rows || 0);
    return leaves.map(function (leaf, leafIndex) {
      if (rowGroups.length === 0) {
        return {
          column: leaf.pathKey,
          typeLabel: formatHeaderType(leaf.element, false),
          min: null,
          max: null,
          nullCount: totalRows === 0 ? "0" : null,
          distinctCount: null,
        };
      }

      var hasAllMin = true;
      var hasAllMax = true;
      var hasAllNullCount = true;
      var globalMin;
      var globalMax;
      var totalNulls = BigInt(0);
      var nonZeroValueGroups = 0;

      for (var rgIdx = 0; rgIdx < rowGroups.length; rgIdx += 1) {
        var rg = rowGroups[rgIdx];
        var col = rg.columns && rg.columns[leafIndex];
        var meta = col && col.meta_data;
        var stats = meta && meta.statistics;
        var numValues = meta && meta.num_values != null ? Number(meta.num_values) : 0;

        if (!stats) {
          hasAllMin = false;
          hasAllMax = false;
          hasAllNullCount = false;
          continue;
        }

        if (stats.null_count === undefined || stats.null_count === null) {
          hasAllNullCount = false;
        } else {
          totalNulls += BigInt(stats.null_count);
        }

        var chunkNulls =
          stats.null_count !== undefined && stats.null_count !== null
            ? Number(stats.null_count)
            : -1;
        var allNullChunk = numValues === 0 || (chunkNulls >= 0 && chunkNulls === numValues);
        if (allNullChunk) {
          continue;
        }
        nonZeroValueGroups += 1;

        var cMin = stats.min_value !== undefined ? stats.min_value : stats.min;
        var cMax = stats.max_value !== undefined ? stats.max_value : stats.max;
        if (cMin === undefined || cMin === null) {
          hasAllMin = false;
        } else if (globalMin === undefined || compareStatValues(cMin, globalMin) < 0) {
          globalMin = cMin;
        }
        if (cMax === undefined || cMax === null) {
          hasAllMax = false;
        } else if (globalMax === undefined || compareStatValues(cMax, globalMax) > 0) {
          globalMax = cMax;
        }
      }

      var minDisplay = null;
      var maxDisplay = null;
      if (hasAllMin && nonZeroValueGroups > 0 && globalMin !== undefined) {
        minDisplay = formatCellForDisplay(globalMin, leaf.element).text;
      }
      if (hasAllMax && nonZeroValueGroups > 0 && globalMax !== undefined) {
        maxDisplay = formatCellForDisplay(globalMax, leaf.element).text;
      }
      var nullDisplay = hasAllNullCount ? formatInt(totalNulls) : null;

      // Distinct count in Parquet is per column chunk and cannot be summed across
      // multiple row groups without HyperLogLog/sketches; only report it when a
      // single row group stores an exact footer distinct_count.
      var distinctDisplay = null;
      if (rowGroups.length === 1) {
        var singleCol = rowGroups[0].columns && rowGroups[0].columns[leafIndex];
        var singleStats = singleCol && singleCol.meta_data && singleCol.meta_data.statistics;
        if (
          singleStats &&
          singleStats.distinct_count !== undefined &&
          singleStats.distinct_count !== null
        ) {
          distinctDisplay = formatInt(singleStats.distinct_count);
        }
      }

      return {
        column: leaf.pathKey,
        typeLabel: formatHeaderType(leaf.element, false),
        min: minDisplay,
        max: maxDisplay,
        nullCount: nullDisplay,
        distinctCount: distinctDisplay,
      };
    });
  }

  async function validateParquetMagicAndFooter(file) {
    if (!file || typeof file.size !== "number") {
      throw new Error("No file was selected.");
    }
    if (file.size < 12) {
      throw new Error(
        "This file is not a valid Parquet file (it is smaller than the 12-byte Parquet header and footer minimum)."
      );
    }
    var headBuf = await file.slice(0, 4).arrayBuffer();
    var tailBuf = await file.slice(file.size - 8, file.size).arrayBuffer();
    var headBytes = new Uint8Array(headBuf);
    var tailView = new DataView(tailBuf);
    var tailBytes = new Uint8Array(tailBuf, 4, 4);

    var headMagic = String.fromCharCode(
      headBytes[0],
      headBytes[1],
      headBytes[2],
      headBytes[3]
    );
    var tailMagic = String.fromCharCode(
      tailBytes[0],
      tailBytes[1],
      tailBytes[2],
      tailBytes[3]
    );

    if (headMagic === "PARE" || tailMagic === "PARE") {
      throw new Error(
        "This Parquet file uses Parquet modular encryption (PARE) and cannot be inspected without decryption keys."
      );
    }
    if (headMagic !== "PAR1" && tailMagic !== "PAR1") {
      throw new Error(
        "This file is not a Parquet file (expected PAR1 magic bytes at the start and end of the file)."
      );
    }
    if (headMagic === "PAR1" && tailMagic !== "PAR1") {
      throw new Error(
        "This Parquet file appears to be truncated (found PAR1 at the start, but the trailing PAR1 footer is missing)."
      );
    }
    if (headMagic !== "PAR1" && tailMagic === "PAR1") {
      throw new Error(
        "This Parquet file has an invalid header (missing leading PAR1 bytes)."
      );
    }
    var footerLength = tailView.getUint32(0, true);
    if (footerLength === 0 || footerLength + 12 > file.size) {
      throw new Error(
        "This Parquet file is truncated or corrupted (the declared footer length exceeds the file size)."
      );
    }
    if (footerLength > MAX_FOOTER_BYTES) {
      throw new Error(
        "This Parquet file's footer metadata exceeds 64 MiB and is too large to parse safely in a browser tab."
      );
    }
  }

  function intersectingRowGroupsInfo(metadata, rowStart, rowEnd) {
    var rowGroups = metadata.row_groups || [];
    var cursor = 0;
    var maxUncompressed = 0;
    var allHaveOffsetIndex = true;
    var count = 0;

    for (var i = 0; i < rowGroups.length; i += 1) {
      var rg = rowGroups[i];
      var rgRows = Number(rg.num_rows || 0);
      var rgStart = cursor;
      var rgEnd = cursor + rgRows;
      cursor = rgEnd;
      if (rgEnd <= rowStart || rgStart >= rowEnd) {
        continue;
      }
      count += 1;
      var uncomp = Number(rg.total_byte_size || 0);
      if (uncomp > maxUncompressed) {
        maxUncompressed = uncomp;
      }
      var cols = rg.columns || [];
      var rgHasIndex =
        cols.length > 0 &&
        cols.every(function (c) {
          return c.offset_index_offset !== undefined && c.offset_index_offset !== null;
        });
      if (!rgHasIndex) {
        allHaveOffsetIndex = false;
      }
    }
    return {
      count: count,
      maxUncompressed: maxUncompressed,
      allHaveOffsetIndex: allHaveOffsetIndex,
    };
  }

  function csvEscapeCell(raw) {
    if (raw === null || raw === undefined) return "";
    var text = typeof raw === "object" ? JSON.stringify(raw) : String(raw);
    if (/^[=+\-@]/.test(text) && !/^[+-]?\d+(\.\d+)?([eE][+-]?\d+)?$/.test(text)) {
      text = "'" + text;
    }
    if (/[",\r\n]/.test(text)) {
      return '"' + text.replace(/"/g, '""') + '"';
    }
    return text;
  }

  function triggerBlobDownload(content, mimeType, downloadName) {
    var blob = new Blob([content], { type: mimeType });
    var url = URL.createObjectURL(blob);
    var link = document.createElement("a");
    link.href = url;
    link.download = downloadName;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.setTimeout(function () {
      URL.revokeObjectURL(url);
    }, 1000);
  }

  function trackFileOpened() {
    // Hard privacy requirement: count ONLY the bare "file_opened" event name,
    // with zero file name, size, schema, or cell content attached.
    if (typeof window.dtcTrackToolEvent === "function") {
      window.dtcTrackToolEvent("file_opened");
    }
  }

  function nextPaint() {
    return new Promise(function (resolve) {
      if (typeof window.requestAnimationFrame === "function") {
        window.requestAnimationFrame(function () {
          window.setTimeout(resolve, 0);
        });
      } else {
        window.setTimeout(resolve, 0);
      }
    });
  }

  function init() {
    var dropzone = document.getElementById("parquet-dropzone");
    var fileInput = document.getElementById("parquet-file-input");
    var pickButton = document.getElementById("parquet-pick-button");
    var errorBox = document.getElementById("parquet-error");
    var errorBody = document.getElementById("parquet-error-body");
    var resultsBox = document.getElementById("parquet-results");
    var liveStatus = document.getElementById("parquet-live-status");

    if (!dropzone || !fileInput || !pickButton || !resultsBox) {
      return;
    }

    var summaryName = document.getElementById("parquet-summary-name");
    var summarySize = document.getElementById("parquet-summary-size");
    var summaryRows = document.getElementById("parquet-summary-rows");
    var summaryGroupsCols = document.getElementById("parquet-summary-groups-cols");
    var summaryCreatedWrap = document.getElementById("parquet-summary-created-wrap");
    var summaryCreated = document.getElementById("parquet-summary-created");

    var schemaTbody = document.getElementById("parquet-schema-tbody");
    var copySchemaBtn = document.getElementById("parquet-copy-schema");
    var pythonCodeEl = document.getElementById("parquet-python-code");
    var copyPythonBtn = document.getElementById("parquet-copy-python");

    var statsTbody = document.getElementById("parquet-stats-tbody");

    var pageStatus = document.getElementById("parquet-page-status");
    var degradedNotice = document.getElementById("parquet-degraded-notice");
    var previewWrap = document.getElementById("parquet-preview-wrap");
    var previewRange = document.getElementById("parquet-preview-range");
    var prevPageBtn = document.getElementById("parquet-prev-page");
    var nextPageBtn = document.getElementById("parquet-next-page");
    var previewThead = document.getElementById("parquet-preview-thead");
    var previewTbody = document.getElementById("parquet-preview-tbody");
    var exportNote = document.getElementById("parquet-export-note");
    var exportCsvBtn = document.getElementById("parquet-export-csv");
    var exportJsonBtn = document.getElementById("parquet-export-json");

    var state = {
      openToken: 0,
      file: null,
      asyncBuffer: null,
      metadata: null,
      topFields: [],
      schemaRows: [],
      leaves: [],
      plainSchemaText: "",
      pythonSnippet: "",
      totalRows: 0,
      pageIndex: 0,
      shownRows: [],
      shownStart: 0,
      shownEnd: 0,
    };

    function announce(message) {
      if (liveStatus) {
        liveStatus.textContent = message;
      }
    }

    function showError(message) {
      resultsBox.hidden = true;
      errorBody.textContent = message;
      errorBox.hidden = false;
      announce(message);
    }

    function clearError() {
      errorBox.hidden = true;
      errorBody.textContent = "";
    }

    function renderSchemaTable(schemaRows) {
      schemaTbody.textContent = "";
      var frag = document.createDocumentFragment();
      for (var i = 0; i < schemaRows.length; i += 1) {
        var r = schemaRows[i];
        var tr = document.createElement("tr");

        var tdName = document.createElement("td");
        tdName.className =
          "parquet-field-name" +
          (r.depth > 0 ? " parquet-depth-" + Math.min(r.depth, 4) : "");
        if (r.depth > 0) {
          var branch = document.createElement("span");
          branch.className = "parquet-tree-branch";
          branch.setAttribute("aria-hidden", "true");
          branch.textContent = "↳";
          tdName.appendChild(branch);
        }
        tdName.appendChild(document.createTextNode(r.name));
        tr.appendChild(tdName);

        var tdPhys = document.createElement("td");
        tdPhys.textContent = r.physical;
        tr.appendChild(tdPhys);

        var tdLog = document.createElement("td");
        tdLog.textContent = r.logical;
        tr.appendChild(tdLog);

        var tdRep = document.createElement("td");
        tdRep.textContent = r.repetition;
        tr.appendChild(tdRep);

        var tdMeaning = document.createElement("td");
        tdMeaning.textContent = r.meaning;
        tr.appendChild(tdMeaning);

        frag.appendChild(tr);
      }
      schemaTbody.appendChild(frag);
    }

    function renderStatsTable(statsRows) {
      statsTbody.textContent = "";
      var frag = document.createDocumentFragment();
      for (var i = 0; i < statsRows.length; i += 1) {
        var s = statsRows[i];
        var tr = document.createElement("tr");

        var tdCol = document.createElement("td");
        var colStrong = document.createElement("span");
        colStrong.className = "parquet-field-name";
        colStrong.textContent = s.column;
        var colType = document.createElement("span");
        colType.className = "parquet-col-type";
        colType.textContent = s.typeLabel;
        tdCol.appendChild(colStrong);
        tdCol.appendChild(colType);
        tr.appendChild(tdCol);

        var metrics = [s.min, s.max, s.nullCount, s.distinctCount];
        for (var m = 0; m < metrics.length; m += 1) {
          var td = document.createElement("td");
          if (metrics[m] === null || metrics[m] === undefined) {
            td.className = "parquet-missing-stat";
            td.textContent = "not stored in this file";
          } else {
            td.textContent = metrics[m];
          }
          tr.appendChild(td);
        }

        frag.appendChild(tr);
      }
      statsTbody.appendChild(frag);
    }

    function renderPreviewHeader(topFields) {
      previewThead.textContent = "";
      var tr = document.createElement("tr");

      var thIdx = document.createElement("th");
      thIdx.scope = "col";
      thIdx.className = "parquet-row-index";
      thIdx.textContent = "#";
      tr.appendChild(thIdx);

      for (var i = 0; i < topFields.length; i += 1) {
        var f = topFields[i];
        var th = document.createElement("th");
        th.scope = "col";
        th.appendChild(document.createTextNode(f.element.name));
        var sub = document.createElement("span");
        sub.className = "parquet-col-type";
        sub.textContent = formatHeaderType(
          f.element,
          Array.isArray(f.children) && f.children.length > 0
        );
        th.appendChild(sub);
        tr.appendChild(th);
      }
      previewThead.appendChild(tr);
    }

    function updateExportLabels(count) {
      var noun = count === 1 ? "1 shown row" : count + " shown rows";
      var csvLabel = exportCsvBtn.querySelector(".cta-label") || exportCsvBtn;
      var jsonLabel = exportJsonBtn.querySelector(".cta-label") || exportJsonBtn;
      csvLabel.textContent = "Download " + noun + " (CSV)";
      jsonLabel.textContent = "Download " + noun + " (JSON)";
      exportCsvBtn.disabled = count === 0;
      exportJsonBtn.disabled = count === 0;
      if (exportNote) {
        exportNote.textContent =
          "Exports only the " +
          noun +
          " currently displayed on this preview page (whole-file conversion is not included).";
      }
    }

    async function loadPreviewPage(pageIndex, token) {
      if (token !== state.openToken) return;
      var totalRows = state.totalRows;
      var totalPages = Math.max(1, Math.ceil(totalRows / PAGE_SIZE));
      var safePage = Math.max(0, Math.min(pageIndex, totalPages - 1));
      state.pageIndex = safePage;

      if (totalRows === 0) {
        degradedNotice.hidden = true;
        previewWrap.hidden = false;
        state.shownRows = [];
        state.shownStart = 0;
        state.shownEnd = 0;
        pageStatus.textContent = "0 rows in file";
        previewRange.textContent = "This Parquet file has a valid schema and 0 rows.";
        previewTbody.textContent = "";
        prevPageBtn.disabled = true;
        nextPageBtn.disabled = true;
        updateExportLabels(0);
        return;
      }

      var rowStart = safePage * PAGE_SIZE;
      var rowEnd = Math.min(totalRows, rowStart + PAGE_SIZE);
      var rgInfo = intersectingRowGroupsInfo(state.metadata, rowStart, rowEnd);

      pageStatus.textContent =
        "Page " + formatInt(safePage + 1) + " of " + formatInt(totalPages);
      prevPageBtn.disabled = safePage === 0;
      nextPageBtn.disabled = rowEnd >= totalRows;

      if (!rgInfo.allHaveOffsetIndex && rgInfo.maxUncompressed > MAX_UNINDEXED_ROW_GROUP_BYTES) {
        state.shownRows = [];
        state.shownStart = rowStart;
        state.shownEnd = rowStart;
        previewWrap.hidden = true;
        degradedNotice.textContent =
          "Row preview is skipped for rows " +
          formatInt(rowStart + 1) +
          "–" +
          formatInt(rowEnd) +
          " because their Parquet row group stores " +
          formatHumanMiB(rgInfo.maxUncompressed) +
          " of uncompressed column data in a single unindexed chunk (browser safety limit: " +
          formatHumanMiB(MAX_UNINDEXED_ROW_GROUP_BYTES) +
          " per unindexed row group). The file summary, schema, Python snippet, and stored footer statistics above remain complete.";
        degradedNotice.hidden = false;
        return;
      }

      degradedNotice.hidden = true;
      previewWrap.hidden = false;
      previewRange.textContent =
        "Loading rows " +
        formatInt(rowStart + 1) +
        "–" +
        formatInt(rowEnd) +
        " of " +
        formatInt(totalRows) +
        "…";

      var reader = window.DtcParquetReader;
      try {
        var rows = await reader.parquetReadObjects({
          file: state.asyncBuffer,
          metadata: state.metadata,
          compressors: reader.compressors,
          rowStart: rowStart,
          rowEnd: rowEnd,
          utf8: false,
          useOffsetIndex: true,
        });
        if (token !== state.openToken) return;

        state.shownRows = rows;
        state.shownStart = rowStart;
        state.shownEnd = rowStart + rows.length;

        previewTbody.textContent = "";
        var frag = document.createDocumentFragment();
        for (var rIdx = 0; rIdx < rows.length; rIdx += 1) {
          var rowObj = rows[rIdx];
          var tr = document.createElement("tr");

          var tdNum = document.createElement("td");
          tdNum.className = "parquet-row-index";
          tdNum.textContent = formatInt(rowStart + rIdx + 1);
          tr.appendChild(tdNum);

          for (var cIdx = 0; cIdx < state.topFields.length; cIdx += 1) {
            var fieldNode = state.topFields[cIdx];
            var fieldName = fieldNode.element.name;
            var formatted = formatCellForDisplay(rowObj[fieldName], fieldNode.element);
            var td = document.createElement("td");
            if (formatted.kind === "null") {
              td.className = "parquet-cell-null";
            } else if (formatted.kind === "binary") {
              td.className = "parquet-cell-binary";
            }
            td.textContent = formatted.text;
            tr.appendChild(td);
          }
          frag.appendChild(tr);
        }
        previewTbody.appendChild(frag);

        if (rows.length === 0) {
          previewRange.textContent = "No rows returned in this range.";
        } else {
          previewRange.textContent =
            "Showing rows " +
            formatInt(rowStart + 1) +
            "–" +
            formatInt(rowStart + rows.length) +
            " of " +
            formatInt(totalRows);
        }
        updateExportLabels(rows.length);
      } catch (err) {
        if (token !== state.openToken) return;
        state.shownRows = [];
        previewWrap.hidden = true;
        degradedNotice.textContent =
          "Could not decode rows " +
          formatInt(rowStart + 1) +
          "–" +
          formatInt(rowEnd) +
          " in the browser (" +
          (err && err.message ? err.message : "row data truncated or unsupported encoding") +
          "). The file summary, schema, and footer statistics above were read directly from the Parquet footer.";
        degradedNotice.hidden = false;
      }
    }

    async function handleFile(file) {
      if (!file) return;
      var reader = window.DtcParquetReader;
      if (!reader) {
        showError("The Parquet reader script is still loading. Please try again in a moment.");
        return;
      }

      state.openToken += 1;
      var token = state.openToken;
      clearError();

      try {
        await validateParquetMagicAndFooter(file);
        var asyncBuffer = reader.asyncBufferFromBlob(file);
        var metadata = await reader.parquetMetadataAsync(asyncBuffer, {
          parsers: {
            // Keep raw BYTE_ARRAY min/max bytes as Uint8Array; decode UTF-8 in
            // formatCellForDisplay only when the schema annotates STRING/UTF8.
            stringFromBytes: function (bytes) {
              return bytes;
            },
          },
        });
        if (token !== state.openToken) return;

        var schemaTree = reader.parquetSchema(metadata);
        var flattened = flattenSchemaTree(schemaTree);
        var topFields = (schemaTree && schemaTree.children) || [];
        var totalRows = Number(metadata.num_rows || 0);
        var numRowGroups = (metadata.row_groups || []).length;

        state.file = file;
        state.asyncBuffer = asyncBuffer;
        state.metadata = metadata;
        state.topFields = topFields;
        state.schemaRows = flattened.rows;
        state.leaves = flattened.leaves;
        state.totalRows = totalRows;
        state.pageIndex = 0;
        state.shownRows = [];
        state.plainSchemaText = buildPlainTextSchema(file.name, flattened.rows);
        state.pythonSnippet = buildPythonSnippet(file.name);

        // Phase 1 (footer-first): render summary, schema, Python snippet, and
        // stored footer statistics BEFORE any row pages are decoded.
        summaryName.textContent = file.name;
        summarySize.textContent = formatByteSize(file.size);
        summaryRows.textContent = formatInt(totalRows);
        var colLabel =
          flattened.leaves.length === 1
            ? "1 leaf column"
            : formatInt(flattened.leaves.length) + " leaf columns";
        if (topFields.length !== flattened.leaves.length) {
          colLabel += " (" + formatInt(topFields.length) + " top-level)";
        }
        var rgLabel =
          numRowGroups === 1
            ? "1 row group"
            : formatInt(numRowGroups) + " row groups";
        summaryGroupsCols.textContent = rgLabel + " · " + colLabel;

        if (metadata.created_by && String(metadata.created_by).trim()) {
          summaryCreated.textContent = String(metadata.created_by).trim();
          summaryCreatedWrap.hidden = false;
        } else {
          summaryCreated.textContent = "";
          summaryCreatedWrap.hidden = true;
        }

        renderSchemaTable(flattened.rows);
        pythonCodeEl.textContent = state.pythonSnippet;
        renderStatsTable(extractFooterColumnStatistics(metadata, flattened.leaves));
        renderPreviewHeader(topFields);

        previewTbody.textContent = "";
        previewRange.textContent =
          totalRows > 0
            ? "Footer and schema loaded. Decoding first " +
              Math.min(PAGE_SIZE, totalRows) +
              " rows…"
            : "0 rows in file.";
        resultsBox.hidden = false;

        trackFileOpened();
        announce(
          "Opened Parquet footer: " +
            formatInt(totalRows) +
            " rows, " +
            colLabel +
            "."
        );

        // Yield a browser paint so footer + schema + statistics are visibly on
        // screen before decoding row group pages.
        await nextPaint();
        await loadPreviewPage(0, token);
      } catch (err) {
        if (token !== state.openToken) return;
        var rawMsg = err && err.message ? String(err.message) : "";
        if (
          rawMsg.indexOf("not a Parquet file") !== -1 ||
          rawMsg.indexOf("not a valid Parquet file") !== -1 ||
          rawMsg.indexOf("truncated") !== -1 ||
          rawMsg.indexOf("invalid header") !== -1 ||
          rawMsg.indexOf("modular encryption") !== -1 ||
          rawMsg.indexOf("exceeds 64 MiB") !== -1
        ) {
          showError(rawMsg);
        } else {
          showError(
            "This file could not be read as a valid Parquet file (the Parquet footer is corrupted or truncated)."
          );
        }
      }
    }

    function flashCopyButton(button, textToCopy, successAnnouncement) {
      var labelNode = button.querySelector(".cta-label") || button;
      var original = labelNode.textContent;
      var onDone = function () {
        labelNode.textContent = "Copied";
        announce(successAnnouncement);
        window.setTimeout(function () {
          labelNode.textContent = original;
        }, 1800);
      };
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(textToCopy).then(onDone, function () {
          announce("Could not copy automatically.");
        });
      }
    }

    pickButton.addEventListener("click", function () {
      fileInput.click();
    });

    fileInput.addEventListener("change", function () {
      var file = fileInput.files && fileInput.files[0];
      if (file) {
        handleFile(file);
        fileInput.value = "";
      }
    });

    var dragDepth = 0;
    function onDragEnter(event) {
      if (!event.dataTransfer) return;
      event.preventDefault();
      dragDepth += 1;
      dropzone.classList.add("is-dragover");
    }
    function onDragOver(event) {
      if (!event.dataTransfer) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
      dropzone.classList.add("is-dragover");
    }
    function onDragLeave(event) {
      if (!event.dataTransfer) return;
      event.preventDefault();
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) {
        dropzone.classList.remove("is-dragover");
      }
    }
    function onDrop(event) {
      if (!event.dataTransfer) return;
      event.preventDefault();
      dragDepth = 0;
      dropzone.classList.remove("is-dragover");
      var file = event.dataTransfer.files && event.dataTransfer.files[0];
      if (file) {
        handleFile(file);
      }
    }

    window.addEventListener("dragenter", onDragEnter);
    window.addEventListener("dragover", onDragOver);
    window.addEventListener("dragleave", onDragLeave);
    window.addEventListener("drop", onDrop);

    if (copySchemaBtn) {
      copySchemaBtn.addEventListener("click", function () {
        if (!state.plainSchemaText) return;
        flashCopyButton(copySchemaBtn, state.plainSchemaText, "Schema copied to clipboard.");
      });
    }

    if (copyPythonBtn) {
      copyPythonBtn.addEventListener("click", function () {
        if (!state.pythonSnippet) return;
        flashCopyButton(
          copyPythonBtn,
          state.pythonSnippet,
          "Python snippet copied to clipboard."
        );
      });
    }

    if (prevPageBtn) {
      prevPageBtn.addEventListener("click", function () {
        if (state.pageIndex > 0) {
          loadPreviewPage(state.pageIndex - 1, state.openToken);
        }
      });
    }

    if (nextPageBtn) {
      nextPageBtn.addEventListener("click", function () {
        var maxPage = Math.ceil(state.totalRows / PAGE_SIZE) - 1;
        if (state.pageIndex < maxPage) {
          loadPreviewPage(state.pageIndex + 1, state.openToken);
        }
      });
    }

    if (exportCsvBtn) {
      exportCsvBtn.addEventListener("click", function () {
        if (!state.shownRows.length) return;
        var headers = state.topFields.map(function (f) {
          return csvEscapeCell(f.element.name);
        });
        var lines = [headers.join(",")];
        for (var i = 0; i < state.shownRows.length; i += 1) {
          var row = state.shownRows[i];
          var cells = state.topFields.map(function (f) {
            var exported = formatCellForExport(row[f.element.name], f.element);
            return csvEscapeCell(exported);
          });
          lines.push(cells.join(","));
        }
        var baseName = (state.file ? state.file.name : "preview").replace(/\.parquet$/i, "");
        var fileName =
          baseName +
          "-rows-" +
          (state.shownStart + 1) +
          "-" +
          state.shownEnd +
          ".csv";
        triggerBlobDownload(lines.join("\r\n") + "\r\n", "text/csv;charset=utf-8", fileName);
      });
    }

    if (exportJsonBtn) {
      exportJsonBtn.addEventListener("click", function () {
        if (!state.shownRows.length) return;
        var records = [];
        for (var i = 0; i < state.shownRows.length; i += 1) {
          var row = state.shownRows[i];
          var out = {};
          for (var c = 0; c < state.topFields.length; c += 1) {
            var f = state.topFields[c];
            out[f.element.name] = formatCellForExport(row[f.element.name], f.element);
          }
          records.push(out);
        }
        var baseName = (state.file ? state.file.name : "preview").replace(/\.parquet$/i, "");
        var fileName =
          baseName +
          "-rows-" +
          (state.shownStart + 1) +
          "-" +
          state.shownEnd +
          ".json";
        triggerBlobDownload(
          JSON.stringify(records, null, 2) + "\n",
          "application/json;charset=utf-8",
          fileName
        );
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
