"""CSS visibility helpers for Taobao card extraction, evaluated on the live DOM.

START_MODULE_CONTRACT
PURPOSE: Preserve rendered price and access-challenge evidence in the card DOM.
SCOPE: Text nodes; hidden/aria-hidden, computed subtree suppression and inherited visibility.
DEPENDS: Browser DOM and CSSOM.
LINKS: M-TAOBAO; R-TAOBAO-CARD-PRICE.
END_MODULE_CONTRACT
"""

RENDERED_TEXT_JS = """
    const styleCache = new WeakMap();
    const rendered = (node) => {
        if (!styleCache.has(node)) styleCache.set(node, window.getComputedStyle(node));
        return styleCache.get(node);
    };
    const concealed = 'script, style, [hidden], [aria-hidden="true" i]';
    // These properties suppress the complete subtree. Unlike CSS
    // visibility, a descendant cannot restore its own rendering.
    const hardHidden = (node) => {
        if (node.matches(concealed)) return true;
        const style = rendered(node);
        return style.display === 'none'
            || style.getPropertyValue('content-visibility') === 'hidden'
            || (style.opacity !== '' && Number(style.opacity.replace(/%$/, '')) === 0);
    };
    const blocked = (node, exclude) => {
        for (; node; node = node.parentElement) if (hardHidden(node) || exclude?.(node)) return true;
        return false;
    };
    // A descendant can restore CSS visibility, but not ancestor display:none.
    const visibleTexts = (root, exclude) => {
        if (blocked(root, exclude)) return '';
        const parts = [];
        const walker = document.createTreeWalker(root, 5, {
            acceptNode(node) {
                if (node.nodeType !== 3) return hardHidden(node) || exclude?.(node) ? 2 : 3;
                const v = rendered(node.parentElement).visibility;
                return v === 'hidden' || v === 'collapse' ? 2 : 1;
            }
        });
        while (walker.nextNode()) parts.push(walker.currentNode.textContent || '');
        return parts.join('');
    };
"""
