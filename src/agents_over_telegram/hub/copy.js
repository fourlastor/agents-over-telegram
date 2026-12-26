// The button beside an invitation link. Without this script, the button stays hidden and the link can be copied by hand.
for (const button of document.querySelectorAll('button[data-copy]')) {
  const text = document.getElementById(button.dataset.copy), said = button.nextElementSibling, label = button.textContent;
  let timer;
  button.hidden = false;
  button.addEventListener('click', async () => {
    let done = 'Copied';
    try {
      await navigator.clipboard.writeText(text.textContent);
    } catch {  // The browser refused. Then the link is selected, so that the person can copy it.
      getSelection().selectAllChildren(text);
      done = 'Selected';
    }
    said.textContent = done === 'Copied' ? 'The link was copied.' : 'The browser did not allow it. The link is selected, so copy it now.';
    button.textContent = done;
    clearTimeout(timer);
    timer = setTimeout(() => (button.textContent = label), 2000);
  });
}
