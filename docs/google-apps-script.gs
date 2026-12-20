// Campus Brief -> Google Calendar "Campus Brief" + Google Doc "Campus Brief - Thông báo".
// Deploy: Web app, Execute as: Me, Who has access: Anyone.
// POSTs {"key": "...", "events": [...], "doc": {...}} (either "events" or "doc" may be omitted/null).
// The first key received is kept in Script Properties; any other key is refused afterwards.
// Only the calendar and Google Doc created by this script are touched.
const CAL_NAME = 'Campus Brief';
const DOC_NAME = 'Campus Brief - Thông báo';

const TONE_COLORS = {
  red:    { fg: '#b3261e', bg: '#fdecea', bold: true },
  orange: { fg: '#8f4700', bg: '#fff3e0', bold: true },
  done:   { fg: '#55585f', bg: '#e2e4ec', bold: false },
  normal: { fg: '#222222', bg: '#ffffff', bold: true },
  none:   { fg: '#55585f', bg: '#eef0f6', bold: true },
};

// Nhãn loại tin theo tone màu
const LABEL_COLORS = {
  diem: '#1e6b3a',
  tb:   '#07539f',
  gap:  '#b3261e',
  sua:  '#8f4700',
  bai:  '#8f4700',
  tl:   '#4b3a9a',
  tt:   '#3a4a86',
  tn:   '#0b6b66',
};

// Asia/Seoul is UTC+9. The Apps Script project may run in a different zone.
function examReminders_(ev) {
  if (!ev.exam || ev.allDay) return null;
  const kst = new Date(Date.parse(ev.start) + 9 * 3600000);
  const minutes = kst.getUTCHours() * 60 + kst.getUTCMinutes();
  const first = minutes < 10 * 60 ? minutes + 3 * 60 : minutes - 8 * 60;
  return [first, 60];
}

function setReminders_(event, minutes, current = event.getPopupReminders(), apply = true) {
  if (current.length === minutes.length && minutes.every(m => current.includes(m))) return false;
  if (!apply) return true;
  event.removeAllReminders();
  minutes.forEach(m => event.addPopupReminder(m));
  return true;
}

function doPost(e) {
  let body;
  try { body = JSON.parse(e.postData.contents); } catch (err) { return out_({ ok: false, error: 'json' }); }
  const props = PropertiesService.getScriptProperties();
  const key = props.getProperty('BELL_KEY');
  if (!key) {
    if (typeof body.key !== 'string' || body.key.length < 24) return out_({ ok: false, error: 'key' });
    props.setProperty('BELL_KEY', body.key);
  } else if (body.key !== key) {
    return out_({ ok: false, error: 'forbidden' });
  }
  const lock = LockService.getScriptLock();
  lock.waitLock(25000);
  try {
    const res = { ok: true, created: 0, updated: 0, same: 0, deleted: 0 };
    // Separate from full sync so even an older deployment ignores this request
    // instead of pruning unrelated events. Preview unless explicitly applying.
    if (Array.isArray(body.examReminders)) {
      const cal = CalendarApp.getCalendarById(props.getProperty('CAL_ID'));
      const map = JSON.parse(props.getProperty('EVENTS') || '{}');
      res.changes = [];
      res.skipped = [];
      body.examReminders.forEach(function (ev) {
        const after = examReminders_(ev);
        if (!after || !/^ann-[^-]+-\d+$/.test(ev.uid)) return;
        const rec = map[ev.uid];
        const event = cal && rec && cal.getEventById(rec.id);
        if (!event || event.isAllDayEvent() || event.getStartTime().getTime() !== Date.parse(ev.start)
            || Date.parse(ev.start) <= Date.now()) {
          res.skipped.push(ev.uid);
          return;
        }
        const before = event.getPopupReminders();
        if (setReminders_(event, after, before, body.apply === true)) {
          res.changes.push({ uid: ev.uid, before, after });
          if (body.apply === true) res.updated++;
        } else res.same++;
      });
      return out_(res);
    }
    if (Array.isArray(body.events)) {
      const cal = calendar_(props);
      const map = JSON.parse(props.getProperty('EVENTS') || '{}');
      const incomingUids = {};
      const incomingAnnIds = {};
      const pruneSet = {};
      if (Array.isArray(body.prune_uids)) {
        body.prune_uids.forEach(function (u) { if (u) pruneSet[String(u)] = true; });
      }
      let taggedCache = null;
      const findByTag = function (uid) {
        if (!taggedCache) {
          taggedCache = {};
          const from = new Date(Date.now() - 7 * 86400 * 1000);
          const to = new Date(Date.now() + 180 * 86400 * 1000);
          cal.getEvents(from, to).forEach(function (existing) {
            const tag = existing.getTag ? existing.getTag('bell_uid') : '';
            if (tag && !taggedCache[tag]) taggedCache[tag] = existing;
          });
        }
        return taggedCache[uid] || null;
      };
      body.events.forEach(function (ev) {
        if (!ev || !ev.uid) return;
        incomingUids[ev.uid] = true;
        const annMatch = /^ann-([^-]+)-\d+$/.exec(String(ev.uid));
        if (annMatch) incomingAnnIds[annMatch[1]] = true;
        const rec = map[ev.uid];
        let event = rec ? cal.getEventById(rec.id) : null;
        if (!event) event = findByTag(ev.uid);
        const reminders = examReminders_(ev);
        if (event && rec && rec.sig === ev.sig) {
          map[ev.uid] = { id: event.getId(), sig: ev.sig };
          if (reminders && setReminders_(event, reminders)) res.updated++;
          else res.same++;
          return;
        }
        const opts = { location: ev.location || '', description: ev.description || '' };
        const hadExisting = Boolean(event);
        const sameAllDay = hadExisting && typeof event.isAllDayEvent === 'function'
          && Boolean(event.isAllDayEvent()) === Boolean(ev.allDay);
        if (hadExisting && sameAllDay) {
          event.setTitle(ev.title || '');
          event.setLocation(opts.location);
          event.setDescription(opts.description);
          if (ev.allDay) {
            event.setAllDayDate(new Date(ev.start));
          } else {
            event.setTime(new Date(ev.start), new Date(ev.end));
            if (reminders) setReminders_(event, reminders);
          }
          if (event.setTag) event.setTag('bell_uid', ev.uid);
          map[ev.uid] = { id: event.getId(), sig: ev.sig };
          res.updated++;
          return;
        }
        if (hadExisting) event.deleteEvent();
        event = ev.allDay
          ? cal.createAllDayEvent(ev.title, new Date(ev.start), opts)
          : cal.createEvent(ev.title, new Date(ev.start), new Date(ev.end), opts);
        if (event.setTag) event.setTag('bell_uid', ev.uid);
        setReminders_(event, reminders || [24 * 60, 60]);
        map[ev.uid] = { id: event.getId(), sig: ev.sig };
        if (rec || hadExisting) res.updated++; else res.created++;
      });
      const kstOffset = 9 * 3600 * 1000;
      const nowMs = Date.now();
      const kstMs = nowMs + kstOffset;
      const startOfTodayKstMs = kstMs - (kstMs % 86400000) - kstOffset;
      Object.keys(map).forEach(function (uid) {
        if (incomingUids[uid]) return;
        const rec = map[uid];
        const stale = rec ? cal.getEventById(rec.id) : null;
        if (!stale) {
          delete map[uid];
          return;
        }
        const when = stale.getStartTime ? stale.getStartTime() : null;
        if (!when || when.getTime() >= startOfTodayKstMs) {
          // For announcement events (ann-<id>-<i>): only delete when the same notice was re-synced with fewer
          // events or explicitly listed in prune_uids (never delete valid future exams from notices >30d old).
          // For task deadlines (asg-/quiz-/disc-): open_tasks always sends all open future deadlines, so a
          // missing future task means it was submitted or removed and should be deleted.
          const staleAnn = /^ann-([^-]+)-\d+$/.exec(String(uid));
          const shouldDelete = pruneSet[uid] || !staleAnn || Boolean(incomingAnnIds[staleAnn[1]]);
          if (shouldDelete) {
            stale.deleteEvent();
            delete map[uid];
            res.deleted++;
          }
        } else if (when.getTime() < startOfTodayKstMs - 7 * 86400 * 1000) {
          // Keep past history on Google Calendar, but prune old map keys to stay well under 9 KB property limit.
          delete map[uid];
        }
      });
      props.setProperty('EVENTS', JSON.stringify(map));
    }
    if (body.doc && typeof body.doc === 'object') {
      res.doc_url = updateDoc_(props, body.doc);
    }
    return out_(res);
  } finally {
    lock.releaseLock();
  }
}

function calendar_(props) {
  const id = props.getProperty('CAL_ID');
  let cal = id ? CalendarApp.getCalendarById(id) : null;
  if (!cal) {
    cal = CalendarApp.createCalendar(CAL_NAME, { timeZone: 'Asia/Seoul' });
    props.setProperty('CAL_ID', cal.getId());
  }
  return cal;
}

function openOrCreateDoc_(props) {
  const id = props.getProperty('DOC_ID');
  if (id) {
    try {
      return DocumentApp.openById(id);
    } catch (err) {
      // Document was deleted or inaccessible; create a fresh one below.
    }
  }
  const doc = DocumentApp.create(DOC_NAME);
  props.setProperty('DOC_ID', doc.getId());
  return doc;
}

function styleHeaderRow_(row) {
  for (let i = 0; i < row.getNumCells(); i++) {
    const cell = row.getCell(i);
    cell.setBackgroundColor('#eef0f6');
    cell.editAsText().setBold(true).setForegroundColor('#55585f').setFontSize(9);
  }
}

function styleLeftCell_(cell, tone) {
  const st = TONE_COLORS[tone] || TONE_COLORS.normal;
  cell.setBackgroundColor(st.bg);
  cell.editAsText().setBold(st.bold).setForegroundColor(st.fg).setFontSize(10);
}

function firstLine_(text) {
  if (!text) return '';
  const lines = String(text).split(/\r?\n/);
  for (let i = 0; i < lines.length; i++) {
    const s = lines[i].trim();
    if (s) return s;
  }
  return '';
}

function appendMetaLine_(body, prefix, url, hasFull, color) {
  if (!prefix && !url && !hasFull) return null;
  const p = body.appendParagraph('');
  p.setSpacingAfter(4);
  const t = p.editAsText();
  let sep = false;
  let eclassStart = -1;
  let eclassEnd = -1;
  let fullRef = null;
  if (prefix) {
    t.appendText(prefix);
    sep = true;
  }
  if (url) {
    if (sep) t.appendText(' - ');
    const label = 'Mở trên eClass';
    eclassStart = t.getText().length;
    t.appendText(label);
    eclassEnd = eclassStart + label.length - 1;
    sep = true;
  }
  if (hasFull) {
    if (sep) t.appendText(' - ');
    const label = 'Xem toàn văn';
    const start = t.getText().length;
    t.appendText(label);
    fullRef = { paragraph: p, start: start, end: start + label.length - 1 };
  }
  if (t.getText().length) {
    t.setFontSize(9).setForegroundColor(color || '#55585f');
  }
  if (url && eclassStart >= 0) {
    t.setLinkUrl(eclassStart, eclassEnd, url);
  }
  return fullRef;
}

function updateDoc_(props, d) {
  const doc = openOrCreateDoc_(props);
  const url = doc.getUrl();
  if (d.sig && props.getProperty('DOC_SIG') === d.sig) {
    return url;
  }
  doc.getBookmarks().forEach(function (bm) { bm.remove(); });
  const body = doc.getBody();
  body.clear();
  body.setMarginTop(36).setMarginBottom(36).setMarginLeft(40).setMarginRight(40);

  const first = body.getChild(0).asParagraph();
  first.setText(d.title || DOC_NAME);
  first.setHeading(DocumentApp.ParagraphHeading.HEADING1);
  const topBookmark = doc.addBookmark(doc.newPosition(first, 0));
  const topLink = '#bookmark=' + topBookmark.getId();
  if (d.subtitle) {
    const sub = body.appendParagraph(d.subtitle);
    sub.editAsText().setFontSize(9).setForegroundColor('#55585f');
    sub.setSpacingAfter(10);
  }

  const fullItems = [];
  const sections = Array.isArray(d.sections) && d.sections.length
    ? d.sections
    : ['deadlines', 'exams', 'notices', 'grades', 'fresh', 'older'];

  const renderSection = function (sec) {
    if (sec === 'deadlines') {
      const deadlines = Array.isArray(d.deadlines) ? d.deadlines : [];
      if (!deadlines.length) return;
      body.appendParagraph('Cần làm').setHeading(DocumentApp.ParagraphHeading.HEADING2);
      const rows = [['Còn lại', 'Hạn', 'Môn', 'Việc']];
      deadlines.forEach(function (r) {
        const work = r.work + (r.also ? ' - ' + (r.also + 1) + ' lớp' : '');
        rows.push([r.left || '', r.due || '', r.course || '', work]);
      });
      const table = body.appendTable(rows);
      table.setBorderColor('#e3e5ee');
      styleHeaderRow_(table.getRow(0));
      deadlines.forEach(function (r, idx) {
        const row = table.getRow(idx + 1);
        styleLeftCell_(row.getCell(0), r.tone);
        for (let c = 1; c < 4; c++) {
          const txt = row.getCell(c).editAsText();
          txt.setFontSize(10).setForegroundColor(r.done ? '#55585f' : '#222222');
          if (r.done) txt.setStrikethrough(true);
        }
        if (r.url && r.work) {
          row.getCell(3).editAsText().setLinkUrl(0, r.work.length - 1, r.url);
        }
      });
      const legend = body.appendParagraph('Số ngày còn lại. Xám: không hạn hoặc đã nộp (✓).');
      legend.editAsText().setFontSize(8.5).setForegroundColor('#55585f');
    } else if (sec === 'exams') {
      const exams = Array.isArray(d.exams) ? d.exams : [];
      if (!exams.length) return;
      body.appendParagraph('📝 Lịch thi').setHeading(DocumentApp.ParagraphHeading.HEADING2);
      const rows = [['Còn lại', 'Ngày & giờ', 'Môn', 'Phòng & ghi chú']];
      exams.forEach(function (r) {
        rows.push([r.left || '', r.when || '', r.course || '', r.notes || '']);
      });
      const table = body.appendTable(rows);
      table.setBorderColor('#e3e5ee');
      styleHeaderRow_(table.getRow(0));
      exams.forEach(function (r, idx) {
        const row = table.getRow(idx + 1);
        styleLeftCell_(row.getCell(0), r.tone);
        for (let c = 1; c < 4; c++) {
          row.getCell(c).editAsText().setFontSize(10).setForegroundColor('#222222');
        }
      });
    } else if (sec === 'notices') {
      const notices = Array.isArray(d.notices) ? d.notices : [];
      if (!notices.length) return;
      body.appendParagraph('Thông báo ngoài Canvas').setHeading(DocumentApp.ParagraphHeading.HEADING2);
      const rows = [['Nguồn', 'Ngày', 'Tiêu đề']];
      notices.forEach(function (r) {
        rows.push([r.source || '', r.date || '', r.title || '']);
      });
      const table = body.appendTable(rows);
      table.setBorderColor('#e3e5ee');
      styleHeaderRow_(table.getRow(0));
      notices.forEach(function (r, idx) {
        const row = table.getRow(idx + 1);
        row.getCell(0).editAsText().setBold(true).setFontSize(9.5).setForegroundColor('#07539f');
        row.getCell(1).editAsText().setFontSize(9.5).setForegroundColor('#55585f');
        row.getCell(2).editAsText().setFontSize(10).setForegroundColor('#222222');
        if (r.url && r.title) {
          row.getCell(2).editAsText().setLinkUrl(0, r.title.length - 1, r.url);
        }
      });
    } else if (sec === 'grades') {
      const grades = Array.isArray(d.grades) ? d.grades : [];
      if (!grades.length) return;
      body.appendParagraph('Điểm mới').setHeading(DocumentApp.ParagraphHeading.HEADING2);
      const rows = [['Điểm', 'Việc', 'Môn', 'Chấm']];
      grades.forEach(function (r) {
        rows.push([r.left || '', r.title || '', r.course || '', r.when || '']);
      });
      const table = body.appendTable(rows);
      table.setBorderColor('#e3e5ee');
      styleHeaderRow_(table.getRow(0));
      grades.forEach(function (r, idx) {
        const row = table.getRow(idx + 1);
        const lt = row.getCell(0).editAsText();
        row.getCell(0).setBackgroundColor('#e3f3e8');
        lt.setBold(true).setForegroundColor('#1e6b3a').setFontSize(10);
        for (let c = 1; c < 4; c++) {
          row.getCell(c).editAsText().setFontSize(10).setForegroundColor('#222222');
        }
        if (r.url && r.title) {
          row.getCell(1).editAsText().setLinkUrl(0, r.title.length - 1, r.url);
        }
      });
    } else if (sec === 'fresh') {
      body.appendParagraph('Mới nhận').setHeading(DocumentApp.ParagraphHeading.HEADING2);
      const fresh = Array.isArray(d.fresh) ? d.fresh : [];
      if (fresh.length && d.fresh_summary) {
        const fs = body.appendParagraph(d.fresh_summary);
        fs.editAsText().setFontSize(9).setForegroundColor('#55585f');
      }
      if (!fresh.length) {
        const empty = body.appendParagraph('Không có gì mới trong 48 giờ qua.');
        empty.editAsText().setFontSize(10).setForegroundColor('#55585f');
      } else {
        fresh.forEach(function (it) {
          const head = body.appendParagraph('');
          head.setSpacingBefore(6).setSpacingAfter(2);
          const ht = head.editAsText();
          if (it.label) {
            const bText = '[' + it.label + '] ';
            ht.appendText(bText);
            ht.setBold(0, bText.length - 1, true);
            ht.setForegroundColor(0, bText.length - 1, LABEL_COLORS[it.tone] || '#07539f');
            ht.setFontSize(0, bText.length - 1, 9.5);
          }
          const titleStart = ht.getText().length;
          const titleText = it.title || '';
          if (titleText) {
            ht.appendText(titleText);
            ht.setBold(titleStart, titleStart + titleText.length - 1, true);
            ht.setForegroundColor(titleStart, titleStart + titleText.length - 1, '#222222');
            ht.setFontSize(titleStart, titleStart + titleText.length - 1, 10.5);
          }
          if (it.change) {
            const ch = body.appendParagraph('Đã sửa: ' + it.change);
            ch.editAsText().setFontSize(9.5).setForegroundColor('#8f4700');
          }
          if (it.summary) {
            const sp = body.appendParagraph(it.summary);
            sp.editAsText().setFontSize(10).setForegroundColor('#222222');
          }
          const hasFull = Boolean(it.body_vi || it.original);
          const linkRef = appendMetaLine_(body, it.received || '', it.url || '', hasFull, '#55585f');
          if (hasFull) {
            fullItems.push({
              title: it.title || '',
              body_vi: it.body_vi || it.summary || '',
              original: it.original || '',
              linkRef: linkRef,
            });
          }
        });
      }
    } else if (sec === 'older') {
      const courses = Array.isArray(d.courses) ? d.courses : [];
      if (!courses.length) return;
      body.appendParagraph('Cũ hơn, theo môn').setHeading(DocumentApp.ParagraphHeading.HEADING2);
      const nav = body.appendParagraph('');
      nav.setSpacingAfter(6);
      const navText = nav.editAsText();
      const navRanges = [];
      navText.appendText('Đi tới môn: ');
      courses.forEach(function (c, i) {
        if (i) navText.appendText(' - ');
        const start = navText.getText().length;
        navText.appendText(c.course);
        navRanges.push({ start: start, end: start + c.course.length - 1 });
      });
      navText.setFontSize(9.5).setForegroundColor('#55585f');
      courses.forEach(function (c, ci) {
        const head = body.appendParagraph(c.course + ' (' + c.count + ' tin)');
        head.setHeading(DocumentApp.ParagraphHeading.HEADING3);
        const cbm = doc.addBookmark(doc.newPosition(head, 0));
        navText.setLinkUrl(navRanges[ci].start, navRanges[ci].end, '#bookmark=' + cbm.getId());
        (c.weeks || []).forEach(function (wk) {
          const wp = body.appendParagraph(wk.week || '');
          wp.setSpacingBefore(4).setSpacingAfter(2);
          wp.editAsText().setBold(true).setFontSize(9).setForegroundColor('#55585f');
          (wk.items || []).forEach(function (it) {
            const tp = body.appendParagraph('');
            tp.setSpacingAfter(2);
            const t = tp.editAsText();
            const tag = '[' + (it.label || '') + '] ';
            t.appendText(tag);
            t.setBold(0, tag.length - 1, true);
            t.setForegroundColor(0, tag.length - 1, LABEL_COLORS[it.tone] || '#07539f');
            const rest = (it.posted ? it.posted.replace(/^đăng /, '') + ' - ' : '') + (it.title || '');
            t.appendText(rest);
            t.setFontSize(10);
            if (rest.length) t.setForegroundColor(tag.length, tag.length + rest.length - 1, '#222222');
            if (it.change) {
              const ch = body.appendParagraph('Đã sửa: ' + it.change);
              ch.editAsText().setFontSize(9).setForegroundColor('#8f4700');
            }
            const summary = it.summary || firstLine_(it.body_vi);
            if (summary) {
              const sp = body.appendParagraph(summary);
              sp.editAsText().setFontSize(9.5).setForegroundColor('#222222');
            }
            const hasFull = Boolean(it.body_vi || it.original);
            const linkRef = appendMetaLine_(body, '', it.url || '', hasFull, '#55585f');
            if (hasFull) {
              fullItems.push({
                title: it.title || '',
                body_vi: it.body_vi || '',
                original: it.original || '',
                linkRef: linkRef,
              });
            }
          });
        });
        const up = body.appendParagraph('↑ Về đầu');
        up.setSpacingAfter(8);
        const ut = up.editAsText();
        ut.setFontSize(9).setForegroundColor('#55585f');
        ut.setLinkUrl(0, ut.getText().length - 1, topLink);
      });
    }
  };

  sections.forEach(renderSection);

  // 6. Toàn văn thông báo
  if (fullItems.length) {
    body.appendParagraph('Toàn văn thông báo').setHeading(DocumentApp.ParagraphHeading.HEADING2);
    fullItems.forEach(function (entry) {
      const h3 = body.appendParagraph(entry.title || 'Thông báo');
      h3.setHeading(DocumentApp.ParagraphHeading.HEADING3);
      const bm = doc.addBookmark(doc.newPosition(h3, 0));
      if (entry.linkRef) {
        entry.linkRef.paragraph.editAsText().setLinkUrl(
          entry.linkRef.start,
          entry.linkRef.end,
          '#bookmark=' + bm.getId()
        );
      }
      if (entry.body_vi) {
        const bp = body.appendParagraph(entry.body_vi);
        bp.editAsText().setFontSize(9.5).setForegroundColor('#222222');
      }
      if (entry.original) {
        const op = body.appendParagraph('Nguyên văn:\n' + entry.original);
        op.editAsText().setFontSize(8.5).setForegroundColor('#55585f');
      }
      const back = body.appendParagraph('↑ Về đầu');
      back.setSpacingAfter(8);
      const bt = back.editAsText();
      bt.setFontSize(9).setForegroundColor('#55585f');
      bt.setLinkUrl(0, bt.getText().length - 1, topLink);
    });
  }

  doc.saveAndClose();
  if (d.sig) props.setProperty('DOC_SIG', d.sig);
  return url;
}

// Run once from the editor so Google asks for Calendar + Google Docs permissions.
function authorize() {
  CalendarApp.getCalendarsByName(CAL_NAME);
  DocumentApp.getActiveDocument();
}

function out_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
