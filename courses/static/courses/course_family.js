/* Course family landing page (/courses/<slug>) behaviour, loaded with
   `defer`; it used to be inlined into the page (intake 1c968197). */

(function () {
  // The stories strip runs the home page's carousel contract: each button
  // names its own scroller by id, so the same one-handler shape serves this
  // page's strip without a new script of its own.
  Array.prototype.forEach.call(
    document.querySelectorAll('[data-scroll]'),
    function (button) {
      var scroller = document.getElementById(button.getAttribute('data-scroll-target'));
      if (!scroller) {
        return;
      }
      button.addEventListener('click', function () {
        var card = scroller.firstElementChild;
        var step = card ? card.getBoundingClientRect().width + 20 : 320;
        var calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        scroller.scrollBy({
          left: step * Number(button.getAttribute('data-scroll')),
          behavior: calm ? 'auto' : 'smooth',
        });
      });
    }
  );
})();
