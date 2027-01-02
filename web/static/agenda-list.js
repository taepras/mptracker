// Filter buttons of an "agenda items spoken on" list (the agenda_spoken macro): show one kind, or all.
document.querySelectorAll('[data-agenda-spoken]').forEach(box => {
  const buttons = [...box.querySelectorAll('.agenda-filter [data-cat]')];
  const sections = [...box.querySelectorAll('section[data-cat]')];
  buttons.forEach(b => b.addEventListener('click', () => {
    buttons.forEach(x => x.classList.toggle('on', x === b));
    sections.forEach(s => { s.hidden = !!b.dataset.cat && s.dataset.cat !== b.dataset.cat; });
  }));
});
