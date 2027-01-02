// Third-party imports
import "jquery"
import "bootstrap"
import "video.js"
import "videojs-youtube/dist/Youtube"
import $ from "jquery"
import banner from "../banner.js"

document.addEventListener("DOMContentLoaded", function() {
  banner()
})
$(document).ready(function() {
  $("body").scrollspy({
    target:       "#tab-bar",
    smoothScroll: true,
    rootMargin:   "0px 0px 0px 0px"
  })
  $(".nav .nav-link").on("click", function() {
    $(".nav .dropdown-toggle").text($(this).text())
    const self = this
    setTimeout(function() {
      $(".nav").find(".active").removeClass("active")
      $(self).addClass("active")
    }, 300)
  })
})
