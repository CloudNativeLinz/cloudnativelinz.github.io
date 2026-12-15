require "kramdown"
require_relative "../_plugins/safe_markdown_filter"

include SafeMarkdownFilter

def render_markdown(markdown)
  html = Kramdown::Document.new(markdown, input: "GFM").to_html
  sanitize_markdown_html(html)
end

def assert(condition, message)
  raise message unless condition
end

script_output = render_markdown("<script>alert(1)</script>")
assert(!script_output.include?("<script"), "raw script markup was not removed")
assert(!script_output.include?("alert(1)"), "script contents were not removed")

link_output = render_markdown(
  "[unsafe](javascript:alert(1)) [safe](https://example.com) **bold**"
)
assert(!link_output.include?('href="javascript:'), "dangerous link scheme was retained")
assert(link_output.include?('href="https://example.com"'), "safe link was removed")
assert(link_output.include?("<strong>bold</strong>"), "Markdown formatting was removed")

puts "Markdown sanitizer tests passed."
