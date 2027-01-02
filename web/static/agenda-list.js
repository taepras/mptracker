// An "agenda items spoken on" list (the agenda_spoken macro): filter buttons to show one kind of item, or all; and
// each item expands to the speeches given under it, taken from the page's speeches.json (its `a` agenda item ids).
//
//   setupAgendaSpeeches(url, opts)  url of the speeches.json; opts as for setupSpeeches (speakerUrl, parties, meetingUrl)
(function () {
  const SHOW = 10;  // speeches shown at first under an item; the rest behind "แสดงเพิ่ม"

  document.querySelectorAll('[data-agenda-spoken]').forEach(box => {
    const buttons = [...box.querySelectorAll('.agenda-filter [data-cat]')];
    const sections = [...box.querySelectorAll('section[data-cat]')];
    buttons.forEach(b => b.addEventListener('click', () => {
      buttons.forEach(x => x.classList.toggle('on', x === b));
      sections.forEach(s => { s.hidden = !!b.dataset.cat && s.dataset.cat !== b.dataset.cat; });
    }));
  });

  window.setupAgendaSpeeches = function (url, opts = {}) {
    document.querySelectorAll('[data-agenda-spoken]').forEach(box => {
      box.querySelectorAll('.ag-toggle').forEach(btn => {
        const list = btn.closest('li').querySelector('.ag-speeches');
        let rendered = false;
        Speeches.collapseOnClick(list);

        function render(data) {
          const ids = new Set(btn.dataset.items.split(' ').map(Number));
          const rows = data.filter(s => s.a && s.a.some(id => ids.has(id)));
          let shown = 0;
          const more = () => {
            list.querySelector('.ag-more-speeches')?.remove();
            list.insertAdjacentHTML('beforeend', rows.slice(shown, shown + SHOW).map(s => Speeches.html(s, opts)).join(''));
            shown += SHOW;
            if (shown < rows.length) {
              list.insertAdjacentHTML('beforeend',
                `<li class="ag-more-speeches"><button type="button" class="chip-btn">แสดงเพิ่ม (อีก ${rows.length - shown} ช่วง)</button></li>`);
              list.lastElementChild.querySelector('button').addEventListener('click', more);
            }
          };
          list.innerHTML = '';
          if (rows.length) more(); else list.innerHTML = '<li class="muted small">ไม่พบคำอภิปราย</li>';
          rendered = true;
        }

        btn.addEventListener('click', () => {
          const open = btn.getAttribute('aria-expanded') !== 'true';
          btn.setAttribute('aria-expanded', open);
          list.hidden = !open;
          if (!open || rendered) return;
          list.innerHTML = '<li class="muted small">กำลังโหลดคำอภิปราย…</li>';
          Speeches.fetch(url).then(render).catch(() => {
            list.innerHTML = '<li class="muted small">โหลดคำอภิปรายไม่สำเร็จ ลองใหม่อีกครั้ง</li>';
            btn.setAttribute('aria-expanded', false);
            list.hidden = true;
          });
        });
      });
    });
  };
})();
