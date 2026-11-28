(() => {
  const button=document.getElementById("folderShareCopy");
  const input=document.getElementById("folderShareUrl");
  const status=document.getElementById("folderShareCopyStatus");
  if(!button||!input||!status)return;
  button.hidden=false;
  button.addEventListener("click",async()=>{
    try{
      await navigator.clipboard.writeText(input.value);
      status.textContent="Ссылка скопирована.";
    }catch(_error){
      input.focus();input.select();
      status.textContent="Выделенная ссылка готова к копированию.";
    }
  });
})();
