(function(){
  var h = new Date().getHours();
  document.getElementById('dashboard-greeting').textContent =
    h < 12 ? 'Good morning' : h < 17 ? 'Good afternoon' : 'Good evening';
})();
