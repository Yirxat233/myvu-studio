/* Read locally selected documents. Only the main text part of an Office ZIP is inflated. */
const StudioDocuments = (() => {
  "use strict";
  const fileLimit = 10 * 1024 * 1024;
  const xmlLimit = 12 * 1024 * 1024;
  const characterLimit = 200000;
  const officeError = "文件结构不完整，或文档已加密。请另存为未加密的文档后重试。";

  async function unpackTextPart(bytes, path) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const u16 = offset => view.getUint16(offset, true);
    const u32 = offset => view.getUint32(offset, true);
    let end = bytes.length - 22;
    const first = Math.max(0, end - 65535);
    while (end >= first && !(u32(end) === 0x06054b50 && end + 22 + u16(end + 20) === bytes.length)) end--;
    if (end < first) throw new Error(officeError);
    let pos = u32(end + 16);
    const decoder = new TextDecoder();
    for (let i = 0; i < u16(end + 10); i++) {
      if (pos + 46 > end || u32(pos) !== 0x02014b50) throw new Error(officeError);
      const nameLength = u16(pos + 28);
      const name = decoder.decode(bytes.subarray(pos + 46, pos + 46 + nameLength));
      const next = pos + 46 + nameLength + u16(pos + 30) + u16(pos + 32);
      if (next > end) throw new Error(officeError);
      if (name === path) {
        const method = u16(pos + 10), size = u32(pos + 24), packed = u32(pos + 20), local = u32(pos + 42);
        if (size > xmlLimit) throw new Error("正文过大，请将文档分成较小的文件。");
        if (u16(pos + 8) & 1 || local + 30 > pos || u32(local) !== 0x04034b50) throw new Error(officeError);
        const offset = local + 30 + u16(local + 26) + u16(local + 28);
        if (offset + packed > pos) throw new Error(officeError);
        const data = bytes.subarray(offset, offset + packed);
        if (method === 0 && data.length === size) return decoder.decode(data);
        if (method !== 8) throw new Error(officeError);
        const stream = new Blob([data]).stream().pipeThrough(new DecompressionStream("deflate-raw"));
        const reader = stream.getReader();
        const output = new Uint8Array(size);
        let used = 0;
        try {
          for (;;) {
            const {done, value} = await reader.read();
            if (done) break;
            if (used + value.length > size) throw new Error(officeError);
            output.set(value, used);
            used += value.length;
          }
        } finally { await reader.cancel().catch(() => {}); }
        if (used !== size) throw new Error(officeError);
        return decoder.decode(output);
      }
      pos = next;
    }
    throw new Error(officeError);
  }

  function officeText(xml, isWord) {
    if (/<!DOCTYPE/i.test(xml)) throw new Error(officeError);
    const doc = new DOMParser().parseFromString(xml, "application/xml");
    if (doc.querySelector("parsererror")) throw new Error(officeError);
    const chunks = [];
    let length = 0;
    function append(text) {
      length += text.length;
      if (length > characterLimit + 1) throw new Error("文稿超过 20 万字，请分成多个文件。");
      chunks.push(text);
    }
    const wordNs = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
    const strictNs = "http://purl.oclc.org/ooxml/wordprocessingml/main";
    const odtNs = "urn:oasis:names:tc:opendocument:xmlns:text:1.0";
    function visit(node, inParagraph) {
      if (node.nodeType === 3) { if (!isWord && inParagraph) append(node.nodeValue); return; }
      if (node.nodeType !== 1) return;
      const tag = node.localName;
      const relevant = isWord ? node.namespaceURI === wordNs || node.namespaceURI === strictNs : node.namespaceURI === odtNs;
      if (relevant && isWord && tag === "del") return;
      if (relevant && tag === "t" && isWord) { append(node.textContent); return; }
      if (relevant && (tag === "tab" || tag === "br" || tag === "cr" || tag === "line-break")) {
        append(tag === "tab" ? "\t" : "\n"); return;
      }
      if (relevant && !isWord && tag === "s") {
        const count = Number(node.getAttributeNS(odtNs, "c") || 1);
        if (!Number.isSafeInteger(count) || count < 1 || count > characterLimit - length) throw new Error(officeError);
        append(" ".repeat(count)); return;
      }
      const paragraph = relevant && (tag === "p" || (!isWord && tag === "h"));
      for (const child of node.childNodes) visit(child, inParagraph || paragraph);
      if (paragraph) append("\n");
    }
    visit(doc.documentElement, false);
    return chunks.join("");
  }

  function plainText(bytes) {
    const [a,b] = bytes;
    if (a === 0xff && b === 0xfe) return new TextDecoder("utf-16le", {fatal:true}).decode(bytes);
    if (a === 0xfe && b === 0xff) return new TextDecoder("utf-16be", {fatal:true}).decode(bytes);
    try { return new TextDecoder("utf-8", {fatal:true}).decode(bytes); }
    catch { return new TextDecoder("gb18030", {fatal:true}).decode(bytes); }
  }

  async function legacyWord(file) {
    const bytes = await file.arrayBuffer();
    const signature = [208, 207, 17, 224, 161, 177, 26, 225];
    if (!signature.every((v, i) => new Uint8Array(bytes)[i] === v)) throw new Error(officeError);
    const worker = new Worker("/static/vendor/word97-reader.js");
    try {
      return await new Promise((resolve, reject) => {
        const fail = () => reject(new Error("无法读取旧版 Word 文档，请另存为未加密的 .docx。"));
        const timeout = setTimeout(fail, 8000);
        worker.onmessage = ({data}) => {
          clearTimeout(timeout);
          if (typeof data.text === "string") resolve(data.text);
          else fail();
        };
        worker.onerror = () => { clearTimeout(timeout); fail(); };
        worker.postMessage(bytes, [bytes]);
      });
    } finally { worker.terminate(); }
  }

  async function read(file) {
    if (file.size > fileLimit) throw new Error("文件超过 10 MB，请选择更小的文件。");
    const ext = file.name.split(".").pop().toLowerCase();
    let text;
    if (["txt","md","markdown"].includes(ext)) {
      try { text = plainText(new Uint8Array(await file.arrayBuffer())); }
      catch { throw new Error("无法识别文字编码，请另存为 UTF-8 文本。"); }
      if (/[\u0000-\u0008\u000e-\u001f]/.test(text)) throw new Error("文件包含非文本数据，请选择文字文件。");
    } else if (ext === "doc") {
      text = await legacyWord(file);
    } else if (ext === "docx" || ext === "odt") {
      const bytes = new Uint8Array(await file.arrayBuffer());
      const isWord = ext === "docx";
      const xml = await unpackTextPart(bytes, isWord ? "word/document.xml" : "content.xml");
      text = officeText(xml, isWord);
    } else {
      throw new Error("请选择页面列出的文字文件格式。");
    }
    text = text.replace(/\r\n?/g, "\n").trim();
    if (!text) throw new Error("文件中没有可读取的正文。");
    if (text.length > characterLimit) throw new Error("文稿超过 20 万字，请分成多个文件。");
    return text;
  }

  function passages(text) {
    const parts = [];
    let start = 0;
    while (start < text.length) {
      let end = Math.min(start + 1200, text.length);
      if (end < text.length) {
        const split = text.lastIndexOf("\n", end - 1);
        if (split >= start + 600) end = split + 1;
        if (/[\uD800-\uDBFF]/.test(text[end - 1])) end--;
      }
      parts.push(text.slice(start, end));
      start = end;
    }
    return parts;
  }
  return {read, passages};
})();
