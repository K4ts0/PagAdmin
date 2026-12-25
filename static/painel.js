// Confirmação antes de ações que afetam uma loja de verdade.
document.addEventListener('submit', (e) => {
  const aviso = e.target.dataset.confirma;
  if (aviso && !window.confirm(aviso)) { e.preventDefault(); return; }
  // Evita o clique duplo, que emitiria duas licenças.
  const botao = e.target.querySelector('button[type=submit], button:not([type])');
  if (botao) setTimeout(() => { botao.disabled = true; }, 0);
});
window.addEventListener('pageshow', () => {
  document.querySelectorAll('button:disabled').forEach((b) => { b.disabled = false; });
});
// "Outra quantidade de dias" só aparece quando escolhida.
document.querySelectorAll('select[data-personalizado]').forEach((sel) => {
  const campo = document.getElementById(sel.dataset.personalizado);
  const mudar = () => {
    const mostrar = sel.value === 'personalizado';
    campo.hidden = !mostrar;
    campo.querySelector('input').required = mostrar;
  };
  sel.addEventListener('change', mudar);
  mudar();
});
