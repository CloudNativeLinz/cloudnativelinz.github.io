require "liquid"
require "sanitize"

module SafeMarkdownFilter
  CONFIG = {
    elements: %w[
      a blockquote br code del div em h1 h2 h3 h4 h5 h6 hr
      li ol p pre span strong sub sup table tbody td th thead tr ul
    ],
    attributes: {
      "a" => %w[href title],
      "code" => %w[class],
      "div" => %w[class],
      "span" => %w[class]
    },
    protocols: {
      "a" => {
        "href" => %w[http https mailto]
      }
    }
  }.freeze

  def sanitize_markdown_html(input)
    Sanitize.fragment(input.to_s, CONFIG)
  end
end

Liquid::Template.register_filter(SafeMarkdownFilter)
