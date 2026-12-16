const commands = document.querySelector('#commands');
const filter = commands.querySelector('input');
const groups = commands.querySelectorAll('.group');
filter.hidden = false;
filter.addEventListener('input', () => {
  const query = filter.value.toLowerCase().trim();
  for (const group of groups) {
    for (const row of group.querySelectorAll('.command')) {
      row.hidden = !row.textContent.toLowerCase().includes(query);
    }
    group.hidden = !group.querySelector('.command:not([hidden])');
  }
  document.querySelector('#none').hidden = !!commands.querySelector('.group:not([hidden])');
});

function openReference() {
  if (location.hash === '#commands') commands.open = true;
}
openReference();
window.addEventListener('hashchange', openReference);
document.querySelector('a[href="#commands"]').addEventListener('click', () => {
  commands.open = true;
});

const output = document.querySelector('output');
let timeout;
for (const button of document.querySelectorAll('[data-copy]')) {
  const source = document.getElementById(button.dataset.copy);
  button.hidden = false;
  button.addEventListener('click', async () => {
    clearTimeout(timeout);
    try {
      await navigator.clipboard.writeText(source.textContent);
      button.textContent = 'Copied';
      button.dataset.done = '';
      output.textContent = 'Copied to clipboard';
      setTimeout(() => {
        button.textContent = 'Copy';
        delete button.dataset.done;
      }, 1700);
    } catch {
      const range = document.createRange();
      range.selectNodeContents(source);
      const selection = getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      output.textContent = 'Clipboard unavailable. Copy the selected text manually.';
    }
    timeout = setTimeout(() => { output.textContent = ''; }, 2600);
  });
}
