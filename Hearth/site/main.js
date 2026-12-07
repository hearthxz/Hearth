(function(){
  // The Download buttons link straight to the installer file, so the browser just downloads it.
  // The GitHub API is only used in the background to show the version, size and release notes.
  var repo=window.HEARTH_REPO||"", ok=/^[\w.-]+\/[\w.-]+$/.test(repo)&&repo.indexOf("OWNER/")!==0;
  var direct="https://github.com/"+repo+"/releases/latest/download/HearthSetup.exe";
  function esc(s){return s.replace(/[&<>"]/g,function(c){return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]})}
  function md(t){var out="",inl=false;t.split(/\r?\n/).forEach(function(l){var m=l.match(/^\s*[-*]\s+(.*)/);
    if(m){if(!inl){out+="<ul>";inl=true}out+="<li>"+esc(m[1]).replace(/\*\*(.+?)\*\*/g,"<b>$1</b>")+"</li>"}
    else{if(inl){out+="</ul>";inl=false}}});return out+(inl?"</ul>":"")}
  var btns=document.querySelectorAll("#dlmain,.dlbtn");
  if(!ok){[].forEach.call(btns,function(b){b.href="#";b.onclick=function(e){e.preventDefault();alert("The download isn't published yet.")}});
    document.getElementById("dlmeta").textContent="Coming soon";return}
  [].forEach.call(btns,function(b){b.href=direct});
  fetch("https://api.github.com/repos/"+repo+"/releases/latest").then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(j){
    var a=(j.assets||[]).filter(function(x){return x.name==="HearthSetup.exe"})[0];
    var v=(j.tag_name||"").replace(/^v/,""), mb=a?Math.round(a.size/1048576)+" MB":"";
    document.getElementById("dlmeta").textContent="Version "+v+(mb?" · "+mb:"")+" · Windows 10 / 11"+(j.published_at?" · released "+new Date(j.published_at).toLocaleDateString():"");
    document.getElementById("hmeta").textContent="Version "+v+" · Windows 10 / 11 · Free"+(mb?" · "+mb:"");
    document.getElementById("fver").textContent="· version "+v;
    var h=md(j.body||"");if(h){document.getElementById("notesbody").innerHTML=h;document.getElementById("notes").style.display="block"}
  }).catch(function(){});
  // Click a screenshot to see it bigger
  var lb=document.getElementById("lb"), li=lb.querySelector("img");
  [].forEach.call(document.querySelectorAll(".shot img"),function(im){im.onclick=function(){li.src=im.src;li.alt=im.alt;lb.hidden=false}});
  lb.onclick=function(){lb.hidden=true};
  document.addEventListener("keydown",function(e){if(e.key==="Escape")lb.hidden=true});
})();
